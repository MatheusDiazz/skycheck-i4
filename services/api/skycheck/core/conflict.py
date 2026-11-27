"""Corridor conflict check: real traffic vs SIM air taxis, 2-10 min ahead (pure, no clock).

Steps (build plan M7, AGENTS.md rules 1-3, 9):
  1. Straight-line dead reckoning of every real (``sim=False``) track with a fresh fix
     (newest fix no older than TRAFFIC_MAX_AGE before ``now``): constant ground velocity and
     vertical rate from the last ~60 s of fixes, radius DR_RADIUS_BASE + DR_RADIUS_PER_MIN x h.
     A fresh track with no usable velocity (one fix, fixes too far apart) is NOT skipped: it is
     held at its newest fix with radius TRAFFIC_UNKNOWN_SPEED_MI_MIN x minutes (capped like a
     learned radius), so near a taxi it is at least "near" (rule 2: unknown is cautious).
  2. Optionally the learned trajectory model (``learned`` callable). If it raises, it is
     ignored: dead reckoning alone still runs, so there are never fewer alerts than with dead
     reckoning only.
  3. Each SIM flight's scheduled position (timing math, constant cruise altitude) at
     now + 2, 3, ... 10 min. Between steps every position is linear, so the closest point of
     approach (CPA) inside each 1-min interval is solved exactly (local flat frame, miles).
  4. Classification per predictor and 1-min interval, with r = that prediction's radius (max
     of the interval's two ends, cautious) and zone = ALERT_LATERAL (x ENTRY_EXIT_ZONE_FACTOR
     within ENTRY_EXIT_WEIGHT_RADIUS of an entry/exit point):
       in_zone : lateral <= zone + r_in somewhere in the interval, and the MINIMUM vertical
                 separation over that stretch <= ALERT_VERTICAL
       near    : the same with ALERT_NEAR_FACTOR x zone + r_near and factor x ALERT_VERTICAL
     Unknown altitude on either side = assumed co-altitude (vertical passes; conservative).
     Learned radii are capped (r_in <= CONFLICT_RADIUS_CAP, r_near <= CONFLICT_NEAR_RADIUS_CAP)
     so a huge uncertainty is advisory "near" instead of flooding red. Dead-reckoning radii are
     never capped (they stay below the cap by construction anyway).
  5. The MORE CAUTIOUS predictor wins, PER SEGMENT: one Conflict per (flight, aircraft,
     segment), its severity the max over both predictors (union), so adding the learned model
     can never move or remove a dead-reckoning hit on any segment. ``predictor="both"`` when
     both reach that severity. An interval spanning two segments counts for both.

Feed staleness (rule 2, traffic feed down -> red NO_DATA) is handled by the cycle, not here.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from skycheck.contracts import Fact, Flight, PredictedPoint, RuleHit, TrackPoint, TrafficTrack
from skycheck.core import fact_ids, geo
from skycheck.core import thresholds as th

Predictor = Literal["dead_reckoning", "learned", "both"]
Severity = Literal["near", "in_zone"]
LearnedFn = Callable[[Sequence[TrackPoint]], list[PredictedPoint]]
Pos3 = tuple[float, float, float | None]  # lat, lon, alt_ft
Pos3R = tuple[float, float, float | None, float]  # lat, lon, alt_ft, radius_mi

_MI_PER_DEG = geo.EARTH_RADIUS_MI * math.pi / 180.0
_SEV_RANK = {None: 0, "near": 1, "in_zone": 2}

# Route ends that are not segment endpoints, mapped to the segment endpoint they attach to
# (routes.geojson waypoints: ORL -> MCO -> ...; ORL-SPC ends at MLB). Used only to orient a
# single-segment flight; multi-segment flights are oriented by the segments' shared endpoints.
ROUTE_END_WAYPOINT: Mapping[str, str] = {"ORL": "MCO", "SPC": "MLB"}


@dataclass(frozen=True)
class Conflict:
    flight_id: str
    icao24: str
    callsign: str | None
    segment_id: str | None
    t_cpa: datetime
    lateral_mi: float
    vertical_ft: float | None
    near_entry_exit: str | None  # ident if the CPA is within ENTRY_EXIT_WEIGHT_RADIUS of one
    predictor: Predictor
    severity: Severity
    zone_lateral_mi: float  # the lateral zone actually applied (entry/exit weighting included)
    radius_mi: float  # the prediction radius used for the reported severity
    # --- added after the M7 safety review; defaults keep hand-built Conflicts working
    observed_at: datetime | None = None  # the aircraft's newest fix
    source: str | None = None  # the traffic track's source ("OpenSky", "adsb.lol", ...)
    more_near: int = 0  # worst "near" per (flight, segment): how many other aircraft are near


# ------------------------------------------------------------------ dead reckoning
def _seconds(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds()


def _clean(track: Sequence[TrackPoint]) -> list[TrackPoint]:
    pts = [p for p in track if math.isfinite(p.lat) and math.isfinite(p.lon)]
    return sorted(pts, key=lambda p: p.t)


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


@dataclass(frozen=True)
class _Velocity:
    last: TrackPoint
    speed_mi_s: float
    bearing_deg: float
    climb_ft_s: float


def _velocity(track: Sequence[TrackPoint]) -> _Velocity | None:
    pts = _clean(track)
    if len(pts) < 2:
        return None
    last = pts[-1]
    lo = last.t - timedelta(seconds=th.DR_LOOKBACK.value)
    cands = [p for p in pts[:-1] if p.t >= lo and _seconds(p.t, last.t) >= th.DR_MIN_SPAN.value]
    if not cands:
        return None
    target = th.DR_TARGET_SPAN.value
    first = min(cands, key=lambda p: (abs(_seconds(p.t, last.t) - target), -p.t.timestamp()))
    dt = _seconds(first.t, last.t)
    dist = geo.haversine_mi(first.lat, first.lon, last.lat, last.lon)
    bearing = _bearing_deg(first.lat, first.lon, last.lat, last.lon) if dist > 0 else 0.0
    climb = 0.0
    if first.alt_ft is not None and last.alt_ft is not None:
        climb = (last.alt_ft - first.alt_ft) / dt
    return _Velocity(last, dist / dt, bearing, climb)


def dr_radius_mi(horizon_min: float) -> float:
    """Dead-reckoning uncertainty radius at `horizon_min` after the newest fix."""
    return th.DR_RADIUS_BASE.value + th.DR_RADIUS_PER_MIN.value * max(0.0, horizon_min)


def _dr_at(v: _Velocity, t: datetime) -> PredictedPoint:
    dt = _seconds(v.last.t, t)
    lat, lon = geo.destination_point(v.last.lat, v.last.lon, v.bearing_deg, v.speed_mi_s * dt)
    alt = None if v.last.alt_ft is None else v.last.alt_ft + v.climb_ft_s * dt
    return PredictedPoint(lat=lat, lon=lon, alt_ft=alt, t=t, radius_mi=dr_radius_mi(dt / 60.0))


def dead_reckon(
    track: Sequence[TrackPoint], horizons_min: Sequence[float] = (2, 4, 6, 8, 10)
) -> list[PredictedPoint]:
    """Straight-line prediction at newest-fix time + each horizon; [] without enough history.

    Needs >= 2 fixes at least DR_MIN_SPAN apart, both within DR_LOOKBACK of the newest fix.
    """
    v = _velocity(track)
    if v is None:
        return []
    return [_dr_at(v, v.last.t + timedelta(minutes=h)) for h in horizons_min]


# ------------------------------------------------------------------ SIM positions
def _endpoint_idents(segment_id: str) -> tuple[str, str]:
    a, _, b = segment_id.partition("-")
    return a, b


def _oriented_lines(
    flight: Flight, segment_lines: Mapping[str, Sequence[tuple[float, float]]]
) -> list[list[tuple[float, float]]]:
    """Each timing's polyline ((lon, lat)), ordered in the flight's direction of travel."""
    lines = [[(float(x), float(y)) for x, y in segment_lines[t.segment_id]] for t in flight.timings]
    for line in lines:
        if len(line) < 2:
            raise ValueError("a segment polyline needs at least two points")
    if len(lines) >= 2:
        out: list[list[tuple[float, float]]] = []
        for i, line in enumerate(lines):
            if i == 0:
                nxt = lines[1]
                # the end shared with the next segment is the exit
                d_end = min(_flat_dist(line[-1], nxt[0]), _flat_dist(line[-1], nxt[-1]))
                d_start = min(_flat_dist(line[0], nxt[0]), _flat_dist(line[0], nxt[-1]))
                out.append(line if d_end <= d_start else line[::-1])
            else:
                prev_end = out[-1][-1]
                fwd = _flat_dist(line[0], prev_end) <= _flat_dist(line[-1], prev_end)
                out.append(line if fwd else line[::-1])
        return out
    a, b = _endpoint_idents(flight.timings[0].segment_id)
    origin = ROUTE_END_WAYPOINT.get(flight.origin, flight.origin)
    dest = ROUTE_END_WAYPOINT.get(flight.destination, flight.destination)
    if origin == a or dest == b:
        return lines
    if origin == b or dest == a:
        return [lines[0][::-1]]
    raise ValueError(
        f"cannot orient {flight.id}: {flight.origin}->{flight.destination} "
        f"on {flight.timings[0].segment_id}"
    )


def _flat_dist(p: tuple[float, float], q: tuple[float, float]) -> float:
    return geo.haversine_mi(p[1], p[0], q[1], q[0])


def _along(line: Sequence[tuple[float, float]], frac: float) -> tuple[float, float]:
    """(lat, lon) at fraction `frac` of the polyline's length."""
    legs = [_flat_dist(line[i], line[i + 1]) for i in range(len(line) - 1)]
    total = sum(legs)
    if total == 0:
        return line[0][1], line[0][0]
    target = max(0.0, min(1.0, frac)) * total
    for i, leg in enumerate(legs):
        if target <= leg or i == len(legs) - 1:
            f = 0.0 if leg == 0 else min(1.0, target / leg)
            (x0, y0), (x1, y1) = line[i], line[i + 1]
            return y0 + f * (y1 - y0), x0 + f * (x1 - x0)
        target -= leg
    raise AssertionError("unreachable")  # pragma: no cover


def _sim_fix(
    flight: Flight, lines: Sequence[Sequence[tuple[float, float]]], t: datetime
) -> tuple[Pos3, str] | None:
    for timing, line in zip(flight.timings, lines, strict=True):
        if timing.enter_at <= t <= timing.exit_at:
            span = _seconds(timing.enter_at, timing.exit_at)
            frac = 0.0 if span <= 0 else _seconds(timing.enter_at, t) / span
            lat, lon = _along(line, frac)
            return (lat, lon, float(flight.cruise_alt_ft)), timing.segment_id
    return None


def sim_position(
    flight: Flight, segment_lines: Mapping[str, Sequence[tuple[float, float]]], t: datetime
) -> Pos3 | None:
    """The SIM taxi's scheduled (lat, lon, alt_ft) at `t`, or None before departure / after
    arrival. Constant cruise altitude (timing math has no climb/descent). Raises ValueError /
    KeyError on geometry it cannot use (the caller fails safe)."""
    if not flight.timings:
        return None
    fix = _sim_fix(flight, _oriented_lines(flight, segment_lines), t)
    return None if fix is None else fix[0]


# ------------------------------------------------------------------ CPA
def _interp_pred(preds: Sequence[PredictedPoint], last: TrackPoint, t: datetime) -> Pos3R | None:
    """Learned prediction at absolute `t`, linear between points; before the first predicted
    point it runs from the newest fix with the first point's radius (cautious). None after the
    last predicted point (dead reckoning still covers it)."""
    pts = sorted(preds, key=lambda p: p.t)
    if not pts or t > pts[-1].t or t < last.t:
        return None
    prev: tuple[float, float, float | None, datetime] = (last.lat, last.lon, last.alt_ft, last.t)
    for p in pts:
        if t <= p.t:
            span = _seconds(prev[3], p.t)
            f = 1.0 if span <= 0 else _seconds(prev[3], t) / span
            # unknown altitude at either end -> None (= assumed co-altitude, conservative)
            alt = None
            if prev[2] is not None and p.alt_ft is not None:
                alt = prev[2] + f * (p.alt_ft - prev[2])
            return (
                prev[0] + f * (p.lat - prev[0]),
                prev[1] + f * (p.lon - prev[1]),
                alt,
                p.radius_mi,
            )
        prev = (p.lat, p.lon, p.alt_ft, p.t)
    return None  # pragma: no cover - t <= pts[-1].t is checked above


@dataclass(frozen=True)
class _Hit:
    severity: Severity
    t_cpa: datetime
    lateral_mi: float
    vertical_ft: float | None
    near_entry_exit: str | None
    zone_mi: float
    radius_mi: float
    margin: float  # lateral - radius - zone (smaller = worse)


def _xy(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    return (lon - lon0) * math.cos(math.radians(lat0)) * _MI_PER_DEG, (lat - lat0) * _MI_PER_DEG


def _lerp(a: float, b: float, s: float) -> float:
    return a + s * (b - a)


def _near_entry(
    points: Sequence[tuple[float, float]], entry_exit: Mapping[str, tuple[float, float]]
) -> str | None:
    best: tuple[float, str] | None = None
    for ident in sorted(entry_exit):
        elat, elon = entry_exit[ident]
        d = min(geo.haversine_mi(lat, lon, elat, elon) for lat, lon in points)
        if d <= th.ENTRY_EXIT_WEIGHT_RADIUS.value and (best is None or d < best[0]):
            best = (d, ident)
    return None if best is None else best[1]


def _within(
    d0: tuple[float, float], v: tuple[float, float], limit: float
) -> tuple[float, float] | None:
    """Sub-interval [lo, hi] of s in [0, 1] where |d0 + v s| <= limit (flat miles), or None."""
    a = v[0] * v[0] + v[1] * v[1]
    c = d0[0] * d0[0] + d0[1] * d0[1] - limit * limit
    if a == 0:
        return (0.0, 1.0) if c <= 0 else None
    b = 2 * (d0[0] * v[0] + d0[1] * v[1])
    disc = b * b - 4 * a * c
    if disc < 0:
        return None
    r = math.sqrt(disc)
    lo, hi = max(0.0, (-b - r) / (2 * a)), min(1.0, (-b + r) / (2 * a))
    return (lo, hi) if lo <= hi else None


def _min_abs(e0: float, e1: float, lo: float, hi: float) -> float:
    """min |e(s)| over [lo, hi] for the linear e(s) = e0 + (e1 - e0) s."""
    x0, x1 = _lerp(e0, e1, lo), _lerp(e0, e1, hi)
    return 0.0 if x0 * x1 <= 0 else min(abs(x0), abs(x1))


def _vmin(alts: tuple[float | None, ...], win: tuple[float, float]) -> float | None:
    """Minimum vertical separation over `win`; None (= assumed co-altitude, conservative) when
    any altitude is unknown. alts = (traffic start, traffic end, SIM start, SIM end)."""
    a0, a1, s0, s1 = alts
    if a0 is None or a1 is None or s0 is None or s1 is None:
        return None
    return _min_abs(a0 - s0, a1 - s1, *win)


def _pair_hits(
    traffic: Sequence[Pos3R | None],
    sim: Sequence[tuple[Pos3, str] | None],
    times: Sequence[datetime],
    entry_exit: Mapping[str, tuple[float, float]],
    *,
    capped: bool,
) -> dict[str, _Hit]:
    """Worst hit per SIM segment for one predictor (an interval spanning two segments counts
    for both). Laterally: inside zone + radius somewhere in the interval; vertically: the
    minimum separation over that same stretch (not only at the lateral CPA)."""
    best: dict[str, _Hit] = {}
    k = th.ALERT_NEAR_FACTOR.value
    vlim = th.ALERT_VERTICAL.value
    for i in range(len(times) - 1):
        a0, a1, b0, b1 = traffic[i], traffic[i + 1], sim[i], sim[i + 1]
        if a0 is None or a1 is None or b0 is None or b1 is None:
            continue
        (s0, seg0), (s1, seg1) = b0, b1
        lat0, lon0 = s0[0], s0[1]
        p0, p1 = _xy(a0[0], a0[1], lat0, lon0), _xy(a1[0], a1[1], lat0, lon0)
        q1 = _xy(s1[0], s1[1], lat0, lon0)
        d0 = p0
        v = (p1[0] - q1[0] - d0[0], p1[1] - q1[1] - d0[1])
        vv = v[0] * v[0] + v[1] * v[1]
        s = 0.0 if vv == 0 else max(0.0, min(1.0, -(d0[0] * v[0] + d0[1] * v[1]) / vv))
        alat, alon = _lerp(a0[0], a1[0], s), _lerp(a0[1], a1[1], s)
        slat, slon = _lerp(s0[0], s1[0], s), _lerp(s0[1], s1[1], s)
        ident = _near_entry([(alat, alon), (slat, slon)], entry_exit)
        zone = th.ALERT_LATERAL.value * (th.ENTRY_EXIT_ZONE_FACTOR.value if ident else 1.0)
        radius = max(a0[3], a1[3])
        r_in = min(radius, th.CONFLICT_RADIUS_CAP.value) if capped else radius
        r_near = min(radius, th.CONFLICT_NEAR_RADIUS_CAP.value) if capped else radius
        alts = (a0[2], a1[2], s0[2], s1[2])
        sev: Severity | None = None
        vert: float | None = None
        used = r_in
        win = _within(d0, v, zone + r_in)
        if win is not None:
            vert = _vmin(alts, win)
            if vert is None or vert <= vlim:
                sev = "in_zone"
        if sev is None:
            win = _within(d0, v, k * zone + r_near)
            if win is not None:
                vert = _vmin(alts, win)
                if vert is None or vert <= k * vlim:
                    sev, used = "near", r_near
        if sev is None:
            continue
        lateral = geo.haversine_mi(alat, alon, slat, slon)
        hit = _Hit(
            severity=sev,
            t_cpa=times[i] + (times[i + 1] - times[i]) * s,
            lateral_mi=lateral,
            vertical_ft=vert,
            near_entry_exit=ident,
            zone_mi=zone,
            radius_mi=used,
            margin=lateral - used - zone,
        )
        for seg in dict.fromkeys((seg0, seg1)):
            old = best.get(seg)
            if old is None or (_SEV_RANK[sev], -hit.margin) > (
                _SEV_RANK[old.severity],
                -old.margin,
            ):
                best[seg] = hit
    return best


def _lookahead_times(now: datetime) -> list[datetime]:
    lo, hi = th.TRAFFIC_LOOKAHEAD_MIN.value, th.TRAFFIC_LOOKAHEAD_MAX.value
    step = th.TRAFFIC_LOOKAHEAD_STEP.value
    n = int(round((hi - lo) / step))
    return [now + timedelta(minutes=lo + k * step) for k in range(n + 1)]


def _hold_at(last: TrackPoint, t: datetime) -> Pos3R:
    """No usable velocity: held at the newest fix, radius growing at the unknown-speed rate."""
    minutes = max(0.0, _seconds(last.t, t) / 60.0)
    return (last.lat, last.lon, last.alt_ft, th.TRAFFIC_UNKNOWN_SPEED_MI_MIN.value * minutes)


def check_conflicts(
    tracks: Sequence[TrafficTrack],
    flights: Sequence[Flight],
    segment_lines: Mapping[str, Sequence[tuple[float, float]]],
    entry_exit: Mapping[str, tuple[float, float]],
    now: datetime,
    learned: LearnedFn | None = None,
) -> list[Conflict]:
    """Predicted conflicts between real traffic and SIM taxis, now + 2..10 min.

    One Conflict per (flight, aircraft, segment) at its worst severity over both predictors,
    sorted by t_cpa, flight id, icao24, segment id. A learned-model exception means dead
    reckoning only for that track. A fresh track without a velocity is held at its newest fix
    with a growing radius (TRAFFIC_UNKNOWN_SPEED_MI_MIN), never skipped.
    """
    times = _lookahead_times(now)
    max_age = th.TRAFFIC_MAX_AGE.value

    sims: list[tuple[Flight, list[tuple[Pos3, str] | None]]] = []
    for f in flights:
        if f.state in ("held", "landed") or not f.timings:
            continue
        if f.timings[-1].exit_at < times[0] or f.timings[0].enter_at > times[-1]:
            continue
        lines = _oriented_lines(f, segment_lines)
        path = [_sim_fix(f, lines, t) for t in times]
        if any(p is not None for p in path):
            sims.append((f, path))
    if not sims:
        return []

    out: list[Conflict] = []
    for tr in tracks:
        if tr.sim:
            continue
        pts = [p for p in _clean(tr.positions) if p.t <= now]
        if not pts or _seconds(pts[-1].t, now) > max_age:
            continue
        v = _velocity(pts)
        base: list[Pos3R | None]
        if v is not None:
            base = []
            for t in times:
                p = _dr_at(v, t)
                base.append((p.lat, p.lon, p.alt_ft, p.radius_mi))
        else:
            base = [_hold_at(pts[-1], t) for t in times]
        ml: list[Pos3R | None] | None = None
        if learned is not None:
            try:
                preds = list(learned(pts))
                ml = [_interp_pred(preds, pts[-1], t) for t in times]
            except Exception:  # noqa: BLE001 - any learned failure -> dead reckoning only
                ml = None
        for f, path in sims:
            h_dr = _pair_hits(base, path, times, entry_exit, capped=v is None)
            h_ml = {} if ml is None else _pair_hits(ml, path, times, entry_exit, capped=True)
            for seg in sorted(set(h_dr) | set(h_ml)):
                out.append(_merge(tr, pts[-1].t, f, seg, h_dr.get(seg), h_ml.get(seg)))
    return _count_near(
        sorted(out, key=lambda c: (c.t_cpa, c.flight_id, c.icao24, c.segment_id or ""))
    )


def _rank(c: Conflict) -> tuple[int, float, str]:
    """Sort key, worst first: severity, then lateral margin, then icao24 (deterministic)."""
    return (-_SEV_RANK[c.severity], c.lateral_mi - c.radius_mi - c.zone_lateral_mi, c.icao24)


def _count_near(conflicts: list[Conflict]) -> list[Conflict]:
    """The worst "near" conflict per (flight, segment) carries how many other aircraft are near."""
    groups: dict[tuple[str, str | None], list[Conflict]] = {}
    for c in conflicts:
        if c.severity == "near":
            groups.setdefault((c.flight_id, c.segment_id), []).append(c)
    lead = {id(min(g, key=_rank)): len(g) - 1 for g in groups.values() if len(g) > 1}
    return [replace(c, more_near=lead[id(c)]) if id(c) in lead else c for c in conflicts]


def _merge(
    tr: TrafficTrack,
    newest: datetime,
    f: Flight,
    segment_id: str,
    h_dr: _Hit | None,
    h_ml: _Hit | None,
) -> Conflict:
    r_dr = 0 if h_dr is None else _SEV_RANK[h_dr.severity]
    r_ml = 0 if h_ml is None else _SEV_RANK[h_ml.severity]
    predictor: Predictor
    hit: _Hit
    if h_dr is not None and h_ml is not None and r_dr == r_ml:
        predictor = "both"
        hit = h_dr if h_dr.margin <= h_ml.margin else h_ml
    elif h_dr is not None and r_dr > r_ml:
        predictor, hit = "dead_reckoning", h_dr
    else:
        if h_ml is None:  # pragma: no cover - only called for segments with a hit
            raise ValueError("no hit to merge")
        predictor, hit = "learned", h_ml
    return Conflict(
        flight_id=f.id,
        icao24=tr.icao24,
        callsign=tr.callsign,
        segment_id=segment_id,
        t_cpa=hit.t_cpa,
        lateral_mi=hit.lateral_mi,
        vertical_ft=hit.vertical_ft,
        near_entry_exit=hit.near_entry_exit,
        predictor=predictor,
        severity=hit.severity,
        zone_lateral_mi=hit.zone_mi,
        radius_mi=hit.radius_mi,
        observed_at=newest,
        source=tr.source,
    )


# ------------------------------------------------------------------ rule hits + facts
def _r1(x: float) -> float:
    return round(x, 1)


def _hhmm(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%H:%MZ")


def _name(c: Conflict) -> str:
    return (c.callsign or "").strip() or c.icao24


def conflict_message(c: Conflict) -> str:
    vert = "altitude unknown" if c.vertical_ft is None else f"{round(c.vertical_ft)} ft"
    where = f" near {c.near_entry_exit} entry" if c.near_entry_exit else ""
    head = f"aircraft {_name(c)} predicted {_r1(c.lateral_mi)} mi / {vert} from {c.flight_id}"
    if c.severity == "in_zone":
        return (
            f"{head}{where} at {_hhmm(c.t_cpa)} (alert zone {_r1(c.zone_lateral_mi):g} mi / "
            f"±{th.ALERT_VERTICAL.value:g} ft, team demo setting)"
        )
    more = (
        f"; and {c.more_near} more aircraft near {c.flight_id} on this segment"
        if c.more_near
        else ""
    )
    return (
        f"advisory: {head}{where} at {_hhmm(c.t_cpa)} — within "
        f"{th.ALERT_NEAR_FACTOR.value:g}× the alert zone after {_r1(c.radius_mi):g} mi "
        f"prediction uncertainty (team demo setting){more}"
    )


def _fact_id(c: Conflict, now: datetime) -> str:
    """One fact per (aircraft, flight, segment); the id is stamped with the cycle time."""
    subject = f"{c.flight_id}-{c.segment_id}" if c.segment_id else c.flight_id
    return fact_ids.traffic(c.icao24, now, subject)


def conflict_fact(c: Conflict, now: datetime, source: str | None = None) -> Fact:
    """The traffic fact cited by the hit; values hold every number in the message.

    `source` names the traffic feed (default: the track's own source, else "OpenSky Network");
    observed_at is the aircraft's newest fix (else `now`)."""
    values: dict[str, float | str] = {
        "lateral_mi": _r1(c.lateral_mi),
        "alert_lateral_mi": _r1(c.zone_lateral_mi),
        "alert_vertical_ft": float(th.ALERT_VERTICAL.value),
        "near_factor_x": float(th.ALERT_NEAR_FACTOR.value),
        "cpa_time_utc": _hhmm(c.t_cpa),
        "minutes_ahead_min": _r1(_seconds(now, c.t_cpa) / 60.0),
        "uncertainty_radius_mi": _r1(c.radius_mi),
        "more_aircraft_count": float(c.more_near),
        "aircraft": _name(c),
        "icao24": c.icao24,
        "flight_id": c.flight_id,
        "severity": c.severity,
        "predictor": c.predictor,
    }
    if c.segment_id:
        values["segment_id"] = c.segment_id
    if c.vertical_ft is not None:
        values["vertical_ft"] = float(round(c.vertical_ft))
    if c.near_entry_exit:
        values["entry_exit"] = c.near_entry_exit
    return Fact(
        id=_fact_id(c, now),
        kind="traffic",
        text=conflict_message(c),
        values=values,
        source=source or c.source or "OpenSky Network",
        observed_at=c.observed_at or now,
        raw_ref=None,
        sim=False,
    )


def traffic_hits(conflicts: Sequence[Conflict], segment_id: str, now: datetime) -> list[RuleHit]:
    """RuleHits for one segment: each in_zone -> red TRAFFIC_IN_ZONE; near -> ONE yellow
    TRAFFIC_NEAR per flight (the worst, its message counting the others).

    Only adds hits (rule 3: traffic can only raise a segment's severity)."""
    mine = [c for c in conflicts if c.segment_id == segment_id]
    worst_near: dict[str, Conflict] = {}
    for c in mine:
        if c.severity == "near":
            cur = worst_near.get(c.flight_id)
            if cur is None or _rank(c) < _rank(cur):
                worst_near[c.flight_id] = c
    keep = [c for c in mine if c.severity == "in_zone"] + [
        worst_near[k] for k in sorted(worst_near)
    ]
    hits: list[RuleHit] = []
    for c in keep:
        red = c.severity == "in_zone"
        hits.append(
            RuleHit(
                rule_id="TRAFFIC_IN_ZONE" if red else "TRAFFIC_NEAR",
                color="red" if red else "yellow",
                message=conflict_message(c),
                observed=_r1(c.lateral_mi),
                threshold=_r1(c.zone_lateral_mi),
                threshold_source=th.ALERT_LATERAL.source,
                fact_ids=[_fact_id(c, now)],
            )
        )
    return hits
