"""Shared geometry + features for the learned trajectory model (#3).

Used by BOTH training (`models/trajectory/`) and inference (`ml/trajectory_model.py`), so a
window is described identically in both places. Pure numpy/math: no network, no clock.

Representation (ADR-free summary; details in `models/trajectory/train.py`):
  * Positions are resampled onto a 60 s grid ending at the newest fix t0
    (t0 - 5 min .. t0, HIST_STEPS + 1 points).
  * A local planar frame is centred on the t0 position and rotated so the current track
    (t0-1 min -> t0) points along +y. x is to the right of the track.
  * Distances in the frame are divided by the current ground speed (mi/min, floored at
    MIN_SPEED_MPH), i.e. expressed in "minutes of travel". Straight constant-speed flight is
    then (0, h) at horizon h minutes whatever the aircraft's speed, so a turn pattern learned
    on a slow Cessna applies to a faster one.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

FEATURE_SET_VERSION = 1
STEP_S = 60.0  # resampling grid
HIST_STEPS = 5  # history = t0-5 min .. t0 (6 grid points)
HORIZONS_MIN: tuple[int, ...] = (2, 4, 6, 8, 10)
MIN_SPEED_MPH = 30.0  # floor for the speed normalisation (hovering / bad velocity)
EE_DIST_CAP_MI = 20.0  # entry/exit distance feature saturates here
EE_DECAY_MI = 10.0  # the bearing-to-entry/exit features fade with distance
MI_PER_DEG_LAT = math.radians(1.0) * 3958.7613  # same Earth radius as core/geo.py

# Raw descriptor layout (before standardisation and group weights).
DESCRIPTOR_NAMES: tuple[str, ...] = (
    *(f"hist_{a}_m{k}" for k in range(1, HIST_STEPS + 1) for a in ("x", "y")),
    "log_speed_mph",
    "vrate_fpm",
    "alt_kft",
    "ee_dist",
    "ee_rel_sin",
    "ee_rel_cos",
)
DESCRIPTOR_GROUPS: tuple[str, ...] = (
    *("hist",) * (2 * HIST_STEPS),
    "speed",
    "vrate",
    "alt",
    "ee",
    "ee",
    "ee",
)


@dataclass(frozen=True)
class Fix:
    """One position. `t` is POSIX seconds (UTC); alt_ft may be unknown."""

    t: float
    lat: float
    lon: float
    alt_ft: float | None


@dataclass(frozen=True)
class Frame:
    """Local frame at t0: origin, heading (deg true) and speed used for normalisation."""

    lat0: float
    lon0: float
    heading_deg: float
    speed_mph: float  # measured over the last minute (unfloored)
    norm_mi_per_min: float  # floored speed in mi/min, the unit of normalised offsets
    alt0_ft: float | None
    t0: float


# ------------------------------------------------------------------ planar helpers
def to_local(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    """East/north miles of (lat, lon) from (lat0, lon0), equirectangular (fine < 30 mi)."""
    k = math.cos(math.radians(lat0))
    return (lon - lon0) * MI_PER_DEG_LAT * k, (lat - lat0) * MI_PER_DEG_LAT


def from_local(east: float, north: float, lat0: float, lon0: float) -> tuple[float, float]:
    k = math.cos(math.radians(lat0))
    return lat0 + north / MI_PER_DEG_LAT, lon0 + east / (MI_PER_DEG_LAT * k)


def rotate_to_track(east: float, north: float, heading_deg: float) -> tuple[float, float]:
    """(east, north) -> (right, forward) for a heading measured clockwise from north."""
    h = math.radians(heading_deg)
    s, c = math.sin(h), math.cos(h)
    return east * c - north * s, east * s + north * c


def rotate_from_track(x: float, y: float, heading_deg: float) -> tuple[float, float]:
    """(right, forward) -> (east, north)."""
    h = math.radians(heading_deg)
    s, c = math.sin(h), math.cos(h)
    return x * c + y * s, -x * s + y * c


# ------------------------------------------------------------------ resampling
def interp(fixes: Sequence[Fix], t: float, max_gap_s: float) -> Fix | None:
    """Linear interpolation at time t between the bracketing fixes.

    None when t is outside the fixes or the bracketing fixes are more than `max_gap_s` apart.
    `fixes` must be sorted by t with unique times.
    """
    if not fixes or t < fixes[0].t or t > fixes[-1].t:
        return None
    lo, hi = 0, len(fixes) - 1
    while hi - lo > 1:  # binary search for the bracket
        mid = (lo + hi) // 2
        if fixes[mid].t <= t:
            lo = mid
        else:
            hi = mid
    a, b = fixes[lo], fixes[hi]
    if a.t == t:
        return a
    if b.t == t:
        return b
    if b.t - a.t > max_gap_s:
        return None
    w = (t - a.t) / (b.t - a.t)
    alt = None
    if a.alt_ft is not None and b.alt_ft is not None:
        alt = a.alt_ft + w * (b.alt_ft - a.alt_ft)
    return Fix(t, a.lat + w * (b.lat - a.lat), a.lon + w * (b.lon - a.lon), alt)


def history_grid(fixes: Sequence[Fix], t0: float, max_gap_s: float) -> list[Fix] | None:
    """Grid points t0 - k*STEP_S for k = HIST_STEPS..0 (oldest first), or None if any is missing."""
    out: list[Fix] = []
    for k in range(HIST_STEPS, -1, -1):
        f = interp(fixes, t0 - k * STEP_S, max_gap_s)
        if f is None:
            return None
        out.append(f)
    return out


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Planar bearing (clockwise from north) from point 1 to point 2."""
    e, n = to_local(lat2, lon2, lat1, lon1)
    return math.degrees(math.atan2(e, n)) % 360.0


def make_frame(grid: Sequence[Fix]) -> Frame:
    """Frame at the last grid point; heading and speed from the last minute."""
    prev, cur = grid[-2], grid[-1]
    e, n = to_local(cur.lat, cur.lon, prev.lat, prev.lon)
    dt_min = (cur.t - prev.t) / 60.0
    dist = math.hypot(e, n)
    speed_mph = dist / dt_min * 60.0 if dt_min > 0 else 0.0
    if dist < 1e-6:  # not moving: use the longest-baseline heading available
        e, n = to_local(cur.lat, cur.lon, grid[0].lat, grid[0].lon)
    heading = math.degrees(math.atan2(e, n)) % 360.0 if (e or n) else 0.0
    norm = max(speed_mph, MIN_SPEED_MPH) / 60.0
    return Frame(cur.lat, cur.lon, heading, speed_mph, norm, cur.alt_ft, cur.t)


def local_norm(frame: Frame, lat: float, lon: float) -> tuple[float, float]:
    """Point in the frame, in minutes of travel at the frame's (floored) speed."""
    e, n = to_local(lat, lon, frame.lat0, frame.lon0)
    x, y = rotate_to_track(e, n, frame.heading_deg)
    return x / frame.norm_mi_per_min, y / frame.norm_mi_per_min


def norm_to_latlon(frame: Frame, x: float, y: float) -> tuple[float, float]:
    e, n = rotate_from_track(
        x * frame.norm_mi_per_min, y * frame.norm_mi_per_min, frame.heading_deg
    )
    return from_local(e, n, frame.lat0, frame.lon0)


# ------------------------------------------------------------------ descriptor
def descriptor(
    grid: Sequence[Fix], frame: Frame, entry_exit: Sequence[tuple[float, float]]
) -> np.ndarray:
    """Raw history descriptor in DESCRIPTOR_NAMES order (float64).

    `entry_exit`: corridor entry/exit points as (lat, lon).
    """
    vals: list[float] = []
    for k in range(1, HIST_STEPS + 1):
        f = grid[-1 - k]
        x, y = local_norm(frame, f.lat, f.lon)
        vals += [x, y]
    vals.append(math.log(max(frame.speed_mph, 1.0)))
    cur, back = grid[-1], grid[-3]
    if cur.alt_ft is not None and back.alt_ft is not None:
        vr = (cur.alt_ft - back.alt_ft) / ((cur.t - back.t) / 60.0)
    else:
        vr = 0.0
    vals.append(vr)
    vals.append(min((cur.alt_ft or 0.0) / 1000.0, 10.0))
    best_d, best_b = math.inf, 0.0
    for lat, lon in entry_exit:
        e, n = to_local(lat, lon, cur.lat, cur.lon)
        d = math.hypot(e, n)
        if d < best_d:
            best_d = d
            best_b = math.degrees(math.atan2(e, n))
    if math.isfinite(best_d):
        rel = math.radians(best_b - frame.heading_deg)
        w = math.exp(-best_d / EE_DECAY_MI)
        vals += [min(best_d, EE_DIST_CAP_MI), w * math.sin(rel), w * math.cos(rel)]
    else:
        vals += [EE_DIST_CAP_MI, 0.0, 0.0]
    return np.asarray(vals, dtype=np.float64)


def nearest_entry_exit_mi(
    lat: float, lon: float, entry_exit: Sequence[tuple[float, float]]
) -> float:
    return min((math.hypot(*to_local(a, b, lat, lon)) for a, b in entry_exit), default=math.inf)


def future_norm(
    fixes: Sequence[Fix], frame: Frame, horizons_min: Sequence[int], max_gap_s: float
) -> tuple[np.ndarray, np.ndarray] | None:
    """Normalised (x, y) offsets (len 2H) and altitude deltas in ft (len H; NaN if unknown).

    None when any horizon has no position (gap or end of track).
    """
    xy: list[float] = []
    dalt: list[float] = []
    for h in horizons_min:
        f = interp(fixes, frame.t0 + h * 60.0, max_gap_s)
        if f is None:
            return None
        x, y = local_norm(frame, f.lat, f.lon)
        xy += [x, y]
        if f.alt_ft is not None and frame.alt0_ft is not None:
            dalt.append(f.alt_ft - frame.alt0_ft)
        else:
            dalt.append(math.nan)
    return np.asarray(xy, dtype=np.float64), np.asarray(dalt, dtype=np.float64)
