"""Straight-line traffic prediction and closest-point-of-approach checks (M7 step 1).

Pure and deterministic: no clock, files, network or LLM. "Now" is a parameter. Every
number comes from `core/thresholds.py` (TEAM DEMO SETTING, shown in the UI).

Safety (AGENTS.md rules 2 and 3):
- A track that cannot be predicted (too few points, stale, non-finite, impossible speed,
  out-of-order or naive times) is returned in `ConflictReport.unpredictable` with a reason.
  It is never reported as "no conflict"; the caller must show a coverage gap.
- Every uncertainty choice is cautious: the uncertainty radius is added to the lateral
  zone, an unknown traffic altitude counts as inside the vertical zone, the vertical zone
  grows with prediction age, and the entry/exit widening only enlarges the zone.
- Results only ever add red/yellow hits. Combining predictors keeps the worse severity.

Model
-----
Velocity: east/north ground speed and vertical rate from the oldest to the newest of the
last `PRED_MAX_POINTS_USED` observations (flat-earth miles around the track).
Position at time t: newest point + velocity * (t - t_last).
Lateral uncertainty radius: `PRED_RADIUS_BASE + PRED_RADIUS_GROWTH * minutes since t_last`
(linear growth; it includes the age of the observation, so an old point has a bigger
radius). Vertical allowance: `PRED_VERT_GROWTH * minutes since t_last`, added to the
vertical zone half-height; unused when the altitude is unknown, which is in-zone anyway.

Check: for each (traffic path, SIM path) pair, sample every `CPA_SAMPLE_STEP` over
[max(now, last observation), now + 10 min] while the SIM flight is airborne. The 2 min
`TRAFFIC_LOOKAHEAD_MIN` only sets where the published predicted points start; the scan
begins at `now`, so a crossing in the next minute, or traffic already in the zone and
moving away, is still caught:
    lateral d = haversine(traffic, sim)
    lateral zone L = ALERT_LATERAL (* ENTRY_EXIT_WIDEN when the SIM position is within
                     ENTRY_EXIT_RADIUS of an entry/exit point)
    TRAFFIC_IN_ZONE (red):  d <= L + radius   and  vertical in zone
    TRAFFIC_NEAR (yellow):  d <= F*L + radius and  vertical within F * zone,
                            F = TRAFFIC_NEAR_FACTOR
    vertical in zone: altitude unknown, or |dz| <= ALERT_VERTICAL (+ vertical allowance).
    Within ENTRY_EXIT_RADIUS of the SIM's first or last waypoint (climb-out, descent) the
    SIM altitude is unknown: traffic from the ground up to cruise altitude + allowance
    is in the vertical zone.
    A sample that cannot be measured (non-finite or out-of-range position/distance) is
    red: never "no conflict".

Caller contract
---------------
- Pass `max_age_s=th.feed_max_age_s("traffic", source)` (live vs replay limit). The
  default is the strict live `TRAFFIC_MAX_AGE`; a replay caller that forgets it only
  gets more tracks reported as unpredictable (cautious).
- `SimPath.departure_at` must be the actual or approved departure, not the scheduled
  one. A held or delayed flight must be re-checked with its new time.
The worst severity over the window wins; the reported CPA is the closest sample (smallest
d) among the samples at that severity. Minutes of warning = first sample at that severity
minus now.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from skycheck.contracts import SEVERITY, Color, PredictedPoint, RuleHit, TrackPoint
from skycheck.core import thresholds as th
from skycheck.core.geo import EARTH_RADIUS_MI, Coordinate, GeometryError, haversine_mi

_MI_PER_DEG_LAT = EARTH_RADIUS_MI * math.pi / 180

Method = Literal["straight_line", "learned"]


# --------------------------------------------------------------------------- prediction


@dataclass(frozen=True)
class TrafficPath:
    """A dead-reckoned track: where it was last seen and how it is moving."""

    icao24: str
    t_ref: datetime
    lat: float
    lon: float
    alt_ft: float | None
    east_mph: float
    north_mph: float
    vrate_fpm: float

    def position_at(self, t: datetime) -> tuple[float, float, float | None]:
        hours = (t - self.t_ref).total_seconds() / 3600
        dlat = self.north_mph * hours / _MI_PER_DEG_LAT
        dlon = self.east_mph * hours / (_MI_PER_DEG_LAT * math.cos(math.radians(self.lat)))
        alt = None
        if self.alt_ft is not None:
            alt = max(0.0, self.alt_ft + self.vrate_fpm * hours * 60)
        return self.lat + dlat, self.lon + dlon, alt

    def radius_mi(self, t: datetime) -> float:
        minutes = max(0.0, (t - self.t_ref).total_seconds() / 60)
        return th.PRED_RADIUS_BASE.value + th.PRED_RADIUS_GROWTH.value * minutes

    def vertical_allowance_ft(self, t: datetime) -> float:
        minutes = max(0.0, (t - self.t_ref).total_seconds() / 60)
        return th.PRED_VERT_GROWTH.value * minutes


@dataclass(frozen=True)
class Prediction:
    path: TrafficPath
    points: tuple[PredictedPoint, ...]  # one per PRED_STEP_MIN, now+2..now+10 min


@dataclass(frozen=True)
class CannotPredict:
    icao24: str
    reason: str


def _aware(t: datetime) -> bool:
    return t.tzinfo is not None and t.utcoffset() is not None


def _finite(*values: float | None) -> bool:
    return all(v is None or (not isinstance(v, bool) and math.isfinite(v)) for v in values)


def predict_track(
    icao24: str,
    points: Sequence[TrackPoint],
    now: datetime,
    max_age_s: float | None = None,
) -> Prediction | CannotPredict:
    """Dead-reckon a track 2..10 min ahead of `now`, or say explicitly why not."""
    limit = th.seconds(th.TRAFFIC_MAX_AGE) if max_age_s is None else max_age_s
    if not _aware(now):
        return CannotPredict(icao24, "now is not timezone-aware")
    if len(points) < th.PRED_MIN_POINTS.value:
        return CannotPredict(icao24, f"only {len(points)} observed point(s)")
    used = list(points[-int(th.PRED_MAX_POINTS_USED.value) :])
    for p in used:
        if not _finite(p.lat, p.lon, p.alt_ft) or abs(p.lat) > 90 or abs(p.lon) > 180:
            return CannotPredict(icao24, "non-finite or out-of-range position")
        if not _aware(p.t):
            return CannotPredict(icao24, "observation time is not timezone-aware")
    if any(b.t <= a.t for a, b in zip(used, used[1:], strict=False)):
        return CannotPredict(icao24, "observations are not in increasing time order")
    first, last = used[0], used[-1]
    age = (now - last.t).total_seconds()
    if age > limit:
        return CannotPredict(icao24, f"last observation is {age:.0f} s old, limit {limit:.0f} s")
    if age < -th.FUTURE_AGE_TOLERANCE_S:
        return CannotPredict(icao24, "last observation is in the future")
    dt = (last.t - first.t).total_seconds()
    if dt < th.PRED_MIN_DT.value:
        return CannotPredict(icao24, f"observations only {dt:.1f} s apart")
    cos_lat = math.cos(math.radians((first.lat + last.lat) / 2))
    east = (last.lon - first.lon) * _MI_PER_DEG_LAT * cos_lat / (dt / 3600)
    north = (last.lat - first.lat) * _MI_PER_DEG_LAT / (dt / 3600)
    if math.hypot(east, north) > th.PRED_MAX_SPEED_MPH.value:
        return CannotPredict(icao24, "implied ground speed is impossible")
    vrate = 0.0  # unknown rate on a known altitude is treated as level; the allowance covers it
    if first.alt_ft is not None and last.alt_ft is not None:
        vrate = (last.alt_ft - first.alt_ft) / (dt / 60)
        if abs(vrate) > th.PRED_MAX_VRATE_FPM.value:
            return CannotPredict(icao24, "implied vertical rate is impossible")
    path = TrafficPath(icao24, last.t, last.lat, last.lon, last.alt_ft, east, north, vrate)
    lo = int(th.TRAFFIC_LOOKAHEAD_MIN.value)
    hi = int(th.TRAFFIC_LOOKAHEAD_MAX.value)
    step = int(th.PRED_STEP_MIN.value)
    out: list[PredictedPoint] = []
    for k in range(lo, hi + 1, step):
        t = now + timedelta(minutes=k)
        lat, lon, alt = path.position_at(t)
        out.append(PredictedPoint(lat=lat, lon=lon, alt_ft=alt, t=t, radius_mi=path.radius_mi(t)))
    return Prediction(path, tuple(out))


# --------------------------------------------------------------------------- SIM paths


@dataclass(frozen=True)
class SimPath:
    """A SIM air taxi: straight legs between waypoints at constant speed and altitude."""

    flight_id: str
    waypoints: tuple[tuple[float, float], ...]  # (lat, lon), at least two
    departure_at: datetime
    cruise_mph: float
    cruise_alt_ft: float

    def __post_init__(self) -> None:
        if len(self.waypoints) < 2:
            raise ValueError("a SIM path needs at least two waypoints")
        if not _aware(self.departure_at):
            raise ValueError("departure_at must be timezone-aware")
        if not _finite(self.cruise_mph, self.cruise_alt_ft) or self.cruise_mph <= 0:
            raise ValueError("cruise speed must be positive and finite")
        for lat, lon in self.waypoints:
            if not _finite(lat, lon) or abs(lat) > 90 or abs(lon) > 180:
                raise ValueError("waypoint is out of range")

    def leg_lengths_mi(self) -> tuple[float, ...]:
        return tuple(
            haversine_mi((a[1], a[0]), (b[1], b[0]))
            for a, b in zip(self.waypoints, self.waypoints[1:], strict=False)
        )


@dataclass(frozen=True)
class SimPosition:
    lat: float
    lon: float
    alt_ft: float


def sim_position_at(path: SimPath, t: datetime) -> SimPosition | None:
    """Where the SIM taxi is at `t`; None before departure or after arrival."""
    if not _aware(t):
        raise ValueError("t must be timezone-aware")
    travelled = (t - path.departure_at).total_seconds() / 3600 * path.cruise_mph
    legs = path.leg_lengths_mi()
    if travelled < 0 or travelled > sum(legs):
        return None
    for a, b, length in zip(path.waypoints, path.waypoints[1:], legs, strict=True):
        if travelled <= length:
            f = 0.0 if length == 0 else travelled / length
            return SimPosition(
                a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, path.cruise_alt_ft
            )
        travelled -= length
    last = path.waypoints[-1]  # float rounding at the very end
    return SimPosition(last[0], last[1], path.cruise_alt_ft)


# --------------------------------------------------------------------------- conflicts


@dataclass(frozen=True)
class Conflict:
    icao24: str
    sim_flight_id: str
    color: Color  # red = TRAFFIC_IN_ZONE, yellow = TRAFFIC_NEAR
    t_first: datetime  # first sample at this severity
    t_cpa: datetime  # closest sample among those at this severity
    min_horizontal_mi: float
    vertical_ft: float | None  # None when the traffic altitude is unknown
    uncertainty_mi: float  # radius at t_cpa
    minutes_of_warning: float  # (t_first - now) in minutes
    hit: RuleHit
    method: Method = "straight_line"

    @property
    def key(self) -> tuple[str, str]:
        return (self.icao24, self.sim_flight_id)


@dataclass(frozen=True)
class ConflictReport:
    conflicts: tuple[Conflict, ...]
    unpredictable: tuple[CannotPredict, ...]  # never "no conflict": show a coverage gap

    @property
    def worst(self) -> Color:
        return worst_color(self.conflicts)


def worst_color(conflicts: Sequence[Conflict]) -> Color:
    best: Color = "green"
    for c in conflicts:
        if SEVERITY[c.color] > SEVERITY[best]:
            best = c.color
    return best


def _near_entry_exit(sim: SimPosition, points: Sequence[Coordinate]) -> bool:
    return any(haversine_mi((sim.lon, sim.lat), p) <= th.ENTRY_EXIT_RADIUS.value for p in points)


def _near_ends(sim: SimPath, sp: SimPosition) -> bool:
    """True within ENTRY_EXIT_RADIUS of the first or last waypoint (climb-out / descent)."""
    r = th.ENTRY_EXIT_RADIUS.value
    return any(
        haversine_mi((sp.lon, sp.lat), (w[1], w[0])) <= r
        for w in (sim.waypoints[0], sim.waypoints[-1])
    )


def _vert_ok(
    alt: float | None,
    dz: float | None,
    ends: bool,
    sim_alt: float,
    vz: float,
    factor: float,
) -> bool:
    """Vertically in zone? Unknown traffic altitude is in. Near the SIM's first/last
    waypoint any altitude from the ground up to cruise + factor * zone is in."""
    if alt is None or dz is None:
        return True
    if ends and 0.0 <= alt <= sim_alt + factor * vz:
        return True
    return dz <= factor * vz


def _hit(color: Color, d: float, dz: float | None, zone: float, radius: float) -> RuleHit:
    red = color == "red"
    limit = zone if red else zone * th.TRAFFIC_NEAR_FACTOR.value
    vert = "altitude unknown" if dz is None else f"{dz:.0f} ft apart"
    return RuleHit(
        rule_id="TRAFFIC_IN_ZONE" if red else "TRAFFIC_NEAR",
        color=color,
        message=(
            f"traffic {d:.2f} mi from SIM flight, zone {limit:.2f} mi "
            f"+ {radius:.2f} mi uncertainty, {vert}"
        ),
        observed=round(d, 3) if math.isfinite(d) else None,
        threshold=round(limit, 3),
        threshold_source=th.ALERT_LATERAL.source,
        fact_ids=[],
    )


def check_pair(
    pred: Prediction,
    sim: SimPath,
    now: datetime,
    entry_exit: Sequence[Coordinate] = (),
) -> Conflict | None:
    """Closest-approach check of one predicted track against one SIM path."""
    path = pred.path
    # Scan from `now` (or the last observation, if later) so a crossing in the next minute
    # or traffic already inside the zone is never skipped. The 2..10 min lookahead only
    # sets the published predicted points.
    lo = max(now, path.t_ref)
    hi = now + timedelta(minutes=th.TRAFFIC_LOOKAHEAD_MAX.value)
    step = timedelta(seconds=th.CPA_SAMPLE_STEP.value)
    zone = th.ALERT_LATERAL.value
    vzone = th.ALERT_VERTICAL.value
    near = th.TRAFFIC_NEAR_FACTOR.value
    best_sev = 0
    first: datetime | None = None
    best: tuple[float, datetime, float | None, float, float] | None = None
    t = lo
    while t <= hi:
        sp = sim_position_at(sim, t)
        if sp is not None:
            lat, lon, alt = path.position_at(t)
            radius = path.radius_mi(t)
            lz = zone * (th.ENTRY_EXIT_WIDEN.value if _near_entry_exit(sp, entry_exit) else 1.0)
            vz = vzone + (0.0 if alt is None else path.vertical_allowance_ft(t))
            try:
                d = haversine_mi((lon, lat), (sp.lon, sp.lat))
            except GeometryError:
                d = math.nan  # unusable position: treated as in zone below
            dz = None if alt is None else abs(alt - sp.alt_ft)
            # Near the first or last waypoint the SIM is climbing or descending, so its
            # altitude is unknown: any traffic altitude from the ground up to cruise
            # (+ allowance) is vertically in zone.
            ends = _near_ends(sim, sp)

            sev = 0
            if not math.isfinite(d) or (dz is not None and not math.isfinite(dz)):
                sev = 2  # cannot measure: never "no conflict"
            elif d <= lz + radius and _vert_ok(alt, dz, ends, sp.alt_ft, vz, 1.0):
                sev = 2
            elif d <= near * lz + radius and _vert_ok(alt, dz, ends, sp.alt_ft, vz, near):
                sev = 1
            if sev:
                if sev > best_sev:
                    best_sev, first, best = sev, t, None
                closer = best is None or (
                    math.isfinite(d) and (not math.isfinite(best[0]) or d < best[0])
                )
                if sev == best_sev and closer:
                    best = (d, t, dz, radius, lz)
        t += step
    if best is None or first is None:
        return None
    d, t_cpa, dz, radius, lz = best
    color: Color = "red" if best_sev == 2 else "yellow"
    return Conflict(
        icao24=path.icao24,
        sim_flight_id=sim.flight_id,
        color=color,
        t_first=first,
        t_cpa=t_cpa,
        min_horizontal_mi=d,
        vertical_ft=dz,
        uncertainty_mi=radius,
        minutes_of_warning=(first - now).total_seconds() / 60,
        hit=_hit(color, d, dz, lz, radius),
    )


def _order(c: Conflict) -> tuple[int, datetime, str, str]:
    return (-SEVERITY[c.color], c.t_first, c.icao24, c.sim_flight_id)


def check_conflicts(
    tracks: Sequence[tuple[str, Sequence[TrackPoint]]],
    sims: Sequence[SimPath],
    now: datetime,
    entry_exit: Sequence[Coordinate] = (),
    max_age_s: float | None = None,
) -> ConflictReport:
    """Predict every track and check it against every SIM path.

    `tracks` is (icao24, observed points oldest first). `entry_exit` is GeoJSON
    (lon, lat) corridor entry/exit points, passed in as data. Tracks that cannot be
    predicted are listed in `unpredictable`.
    """
    conflicts: list[Conflict] = []
    bad: list[CannotPredict] = []
    for icao24, pts in tracks:
        pred = predict_track(icao24, pts, now, max_age_s)
        if isinstance(pred, CannotPredict):
            bad.append(pred)
            continue
        for sim in sims:
            c = check_pair(pred, sim, now, entry_exit)
            if c is not None:
                conflicts.append(c)
    conflicts.sort(key=_order)
    return ConflictReport(tuple(conflicts), tuple(bad))


def combine_predictions(
    straight: Sequence[Conflict], learned: Sequence[Conflict]
) -> tuple[Conflict, ...]:
    """Per (icao24, SIM flight) keep the more cautious predictor; pairs seen by only one
    predictor are kept. Output severity is never lower than either input (rule 3).
    Ties keep the earlier warning, then the straight-line result."""
    merged: dict[tuple[str, str], Conflict] = {}
    for c in [*straight, *(replace(x, method="learned") for x in learned)]:
        cur = merged.get(c.key)
        if cur is None:
            merged[c.key] = c
            continue
        a, b = SEVERITY[c.color], SEVERITY[cur.color]
        if a > b or (a == b and c.t_first < cur.t_first):
            merged[c.key] = c
    return tuple(sorted(merged.values(), key=_order))
