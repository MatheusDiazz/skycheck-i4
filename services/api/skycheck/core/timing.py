"""Flight timing math: when does a flight enter and leave each segment? (pure, no clock)

time = distance / speed. Distances come from the committed segment polylines (`core/geo`), so
the numbers are the same on every machine and every replay. There is NO climb/descent or taxi
allowance: the flight "enters" its first segment at `departure_at` and leaves each segment
`length / cruise_mph` later. That is a simplification (real flights are slower at the ends);
if the team wants an allowance it must be added to `core/thresholds.py` as a TEAM DEMO SETTING.

Times are rounded to whole seconds so a replayed day is bit-for-bit repeatable.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta

from skycheck.contracts import FlightSegmentTiming
from skycheck.core import geo
from skycheck.core.thresholds import CRUISE_MPH_MAX, CRUISE_MPH_MIN


def polyline_length_mi(line: Sequence[tuple[float, float]]) -> float:
    """Length of a (lon, lat) polyline in statute miles (great-circle legs)."""
    if len(line) < 2:
        raise ValueError("a segment polyline needs at least two points")
    return sum(
        geo.haversine_mi(a[1], a[0], b[1], b[0]) for a, b in zip(line[:-1], line[1:], strict=True)
    )


def travel_seconds(distance_mi: float, cruise_mph: float) -> int:
    """Whole seconds to fly `distance_mi` at `cruise_mph` (FDOT plan p.3: 120-200 mph)."""
    if not (math.isfinite(distance_mi) and distance_mi >= 0):
        raise ValueError(f"bad distance: {distance_mi!r}")
    if not (
        math.isfinite(cruise_mph) and CRUISE_MPH_MIN.value <= cruise_mph <= CRUISE_MPH_MAX.value
    ):
        raise ValueError(f"cruise speed {cruise_mph!r} mph outside the 120-200 mph envelope")
    return round(distance_mi / cruise_mph * 3600)


def segment_timings(
    segments: Sequence[tuple[str, float]], departure_at: datetime, cruise_mph: float
) -> list[FlightSegmentTiming]:
    """Enter/exit per segment, in flight order. `segments` = [(segment_id, length_mi), ...].

    The first enter_at is the departure; each next enter_at is the previous exit_at.
    """
    if departure_at.tzinfo is None:
        raise ValueError("departure_at must be timezone-aware (UTC)")
    out: list[FlightSegmentTiming] = []
    t = departure_at
    for seg_id, length_mi in segments:
        end = t + timedelta(seconds=travel_seconds(length_mi, cruise_mph))
        out.append(FlightSegmentTiming(segment_id=seg_id, enter_at=t, exit_at=end))
        t = end
    return out
