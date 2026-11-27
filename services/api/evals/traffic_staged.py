"""Staged close calls for the traffic eval (M7): synthetic intruders, seeded and labeled.

A staged intruder is a made-up aircraft (icao24 ``stg###``, callsign ``STAGED#``) whose path is
built to pass ``miss_mi`` (0.3-0.8 mi) laterally and ``dv_ft`` (<= 300 ft) vertically from a
SIM taxi's scheduled position at a known time ``t_event``. Its fixes are every 10 s with small
seeded noise, from ``LEAD_MIN`` before ``t_event`` to ``TAIL_MIN`` after. It is injected into
the recorded traffic as ordinary state vectors (the code under test cannot tell it apart), and
the eval result lists every staged call with ``staged: true, sim: true`` (safety rule 8).

Geometry is solved in a local flat frame (miles) centred on the taxi at ``t_event``: the
intruder's offset at ``t_event`` is perpendicular to the RELATIVE velocity, so with a straight
taxi path the closest point of approach is exactly ``miss_mi`` at ``t_event``. The taxi path is
a polyline, so the real CPA can only be closer; `true_cpa` measures it.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from skycheck.contracts import Flight
from skycheck.core import conflict, geo

Kind = Literal["head_on", "crossing_90", "overtaking", "entry_exit", "climbing", "junction"]
KINDS: tuple[Kind, ...] = (
    "head_on",
    "crossing_90",
    "overtaking",
    "entry_exit",
    "climbing",
    "junction",
)
LEAD_MIN = 15.0  # intruder exists from t_event - 15 min (brief: >= 12 min)
TAIL_MIN = 5.0
FIX_S = 10.0
POS_NOISE_MI = 0.01  # ~16 m, 1 sigma per axis (ADS-B NACp-like)
ALT_NOISE_FT = 20.0
M_TO_FT = 3.280839895
MPH_TO_MI_S = 1.0 / 3600.0
_MI_PER_DEG = geo.EARTH_RADIUS_MI * math.pi / 180.0

# Waypoints where two segments meet (not entry/exit points), for the "junction" geometry.
JUNCTIONS: tuple[str, ...] = ("ISM", "LAL")
# intruder heading relative to the taxi's (deg), speed (mph), climb (ft/min)
_GEOMETRY: Mapping[Kind, tuple[float, float, float]] = {
    "head_on": (180.0, 150.0, 0.0),
    "crossing_90": (90.0, 140.0, 0.0),
    "overtaking": (0.0, 0.0, 0.0),  # speed = taxi + OVERTAKE_MPH
    "entry_exit": (60.0, 120.0, 0.0),
    "climbing": (135.0, 130.0, 500.0),
    "junction": (90.0, 130.0, 0.0),
}
OVERTAKE_MPH = 70.0
CLIMB_FROM_BELOW_FT = 2000.0  # the climbing intruder levels this far below its t_event altitude
MIN_ALT_FT = 400.0


@dataclass(frozen=True)
class Fix:
    t: datetime
    lat: float
    lon: float
    alt_ft: float
    track_deg: float
    speed_mph: float
    climb_fpm: float


@dataclass
class StagedCall:
    id: str
    icao24: str
    callsign: str
    kind: Kind
    flight_id: str
    t_event: datetime
    miss_mi: float  # designed lateral separation at t_event
    dv_ft: float  # designed vertical separation at t_event (signed: + = intruder above)
    taxi_alt_ft: float
    near: str | None  # entry/exit or junction ident it was placed at, if any
    fixes: list[Fix] = field(default_factory=list)
    true_cpa_mi: float | None = None
    true_cpa_vertical_ft: float | None = None
    true_cpa_at: datetime | None = None

    def fix_at(self, t: datetime) -> Fix | None:
        """The newest fix at or before `t` that is at most FIX_S old (what a feed would show)."""
        if not self.fixes or t < self.fixes[0].t or t > self.fixes[-1].t + timedelta(seconds=FIX_S):
            return None
        i = int((t - self.fixes[0].t).total_seconds() // FIX_S)
        return self.fixes[min(i, len(self.fixes) - 1)]

    def state_vector(self, fix: Fix) -> str:
        """OpenSky state-vector layout (ingest/opensky.py): altitudes in metres, speed m/s."""
        epoch = int(fix.t.timestamp())
        alt_m = fix.alt_ft / M_TO_FT
        s = [
            self.icao24,
            f"{self.callsign:<8}",
            "STAGED (eval, sim)",
            epoch,
            epoch,
            round(fix.lon, 6),
            round(fix.lat, 6),
            round(alt_m, 2),
            False,
            round(fix.speed_mph * 0.44704, 2),
            round(fix.track_deg, 1),
            round(fix.climb_fpm / M_TO_FT / 60.0, 2),
            None,
            round(alt_m, 2),
            None,
            False,
            0,
        ]
        return json.dumps(s, separators=(",", ":"))


def seeded_rng(*parts: str) -> random.Random:
    digest = hashlib.sha256(":".join(("skycheck-traffic-eval", *parts)).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))  # noqa: S311 - simulation


def _xy(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    return (lon - lon0) * math.cos(math.radians(lat0)) * _MI_PER_DEG, (lat - lat0) * _MI_PER_DEG


def _latlon(x: float, y: float, lat0: float, lon0: float) -> tuple[float, float]:
    return lat0 + y / _MI_PER_DEG, lon0 + x / (_MI_PER_DEG * math.cos(math.radians(lat0)))


def taxi_velocity(
    flight: Flight, lines: Mapping[str, Sequence[tuple[float, float]]], t: datetime
) -> tuple[float, float, float, float] | None:
    """(lat, lon, ve, vn) of the SIM taxi at t, velocity in mi/s from +-15 s (None if not
    airborne over that span)."""
    here = conflict.sim_position(flight, lines, t)
    a = conflict.sim_position(flight, lines, t - timedelta(seconds=15))
    b = conflict.sim_position(flight, lines, t + timedelta(seconds=15))
    if here is None or a is None or b is None:
        return None
    ax, ay = _xy(a[0], a[1], here[0], here[1])
    bx, by = _xy(b[0], b[1], here[0], here[1])
    return here[0], here[1], (bx - ax) / 30.0, (by - ay) / 30.0


def build_call(
    call_id: str,
    icao24: str,
    kind: Kind,
    flight: Flight,
    t_event: datetime,
    lines: Mapping[str, Sequence[tuple[float, float]]],
    rng: random.Random,
    *,
    miss_mi: float | None = None,
    dv_ft: float | None = None,
    near: str | None = None,
) -> StagedCall:
    """One staged intruder against `flight` at `t_event` (geometry `kind`)."""
    kin = taxi_velocity(flight, lines, t_event)
    if kin is None:
        raise ValueError(f"{flight.id} is not airborne around {t_event:%H:%M:%S}Z")
    lat0, lon0, ve, vn = kin
    taxi_speed = math.hypot(ve, vn)
    taxi_hdg = math.degrees(math.atan2(ve, vn)) % 360.0
    rel_hdg, mph, climb_fpm = _GEOMETRY[kind]
    if kind == "overtaking":
        mph = taxi_speed / MPH_TO_MI_S + OVERTAKE_MPH
    side = rng.choice((-1.0, 1.0))
    hdg = (taxi_hdg + side * rel_hdg) % 360.0
    spd = mph * MPH_TO_MI_S
    vi = (spd * math.sin(math.radians(hdg)), spd * math.cos(math.radians(hdg)))
    w = (vi[0] - ve, vi[1] - vn)
    wn = math.hypot(*w) or 1.0
    d = miss_mi if miss_mi is not None else rng.uniform(0.3, 0.8)
    dv = dv_ft if dv_ft is not None else rng.choice((-1.0, 1.0)) * rng.uniform(0.0, 300.0)
    if kind == "climbing":
        dv = abs(dv) if dv_ft is None else dv  # climbs up through/near the taxi's altitude
    side2 = rng.choice((-1.0, 1.0))
    off = (side2 * -w[1] / wn * d, side2 * w[0] / wn * d)
    taxi_alt = float(flight.cruise_alt_ft)
    alt_event = taxi_alt + dv
    low = max(MIN_ALT_FT, alt_event - CLIMB_FROM_BELOW_FT)

    call = StagedCall(
        id=call_id,
        icao24=icao24,
        callsign=f"STAGED{call_id.rsplit('-', 1)[-1]}",
        kind=kind,
        flight_id=flight.id,
        t_event=t_event,
        miss_mi=d,
        dv_ft=dv,
        taxi_alt_ft=taxi_alt,
        near=near,
    )
    n = int((LEAD_MIN + TAIL_MIN) * 60 / FIX_S) + 1
    t0 = t_event - timedelta(minutes=LEAD_MIN)
    for k in range(n):
        t = t0 + timedelta(seconds=k * FIX_S)
        dt = (t - t_event).total_seconds()
        x = off[0] + vi[0] * dt + rng.gauss(0.0, POS_NOISE_MI)
        y = off[1] + vi[1] * dt + rng.gauss(0.0, POS_NOISE_MI)
        lat, lon = _latlon(x, y, lat0, lon0)
        if climb_fpm:
            alt = max(low, alt_event + climb_fpm * dt / 60.0)
            fpm = climb_fpm if alt > low else 0.0
        else:
            alt, fpm = alt_event, 0.0
        alt += rng.gauss(0.0, ALT_NOISE_FT)
        call.fixes.append(Fix(t, lat, lon, alt, hdg, mph, fpm))
    _true_cpa(call, flight, lines, off, vi, alt_event, low, climb_fpm, lat0, lon0)
    return call


def _true_cpa(
    call: StagedCall,
    flight: Flight,
    lines: Mapping[str, Sequence[tuple[float, float]]],
    off: tuple[float, float],
    vi: tuple[float, float],
    alt_event: float,
    low: float,
    climb_fpm: float,
    lat0: float,
    lon0: float,
) -> None:
    """Noise-free CPA against the scheduled taxi over t_event +-5 min (1 s steps)."""
    best: tuple[float, float, datetime] | None = None
    for s in range(-300, 301):
        t = call.t_event + timedelta(seconds=s)
        p = conflict.sim_position(flight, lines, t)
        if p is None:
            continue
        lat, lon = _latlon(off[0] + vi[0] * s, off[1] + vi[1] * s, lat0, lon0)
        lateral = geo.haversine_mi(lat, lon, p[0], p[1])
        alt = max(low, alt_event + climb_fpm * s / 60.0) if climb_fpm else alt_event
        vert = abs(alt - (p[2] or 0.0))
        if best is None or lateral < best[0]:
            best = (lateral, vert, t)
    if best is not None:
        call.true_cpa_mi, call.true_cpa_vertical_ft, call.true_cpa_at = best
