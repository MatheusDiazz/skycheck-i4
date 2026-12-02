"""Flight timing math: when does a flight enter and leave each segment? Pure, no clock.

A flight flies its legs in order at one constant cruise speed (the plan's p.3 envelope),
so the time on a leg is its great-circle length over the speed. Distances come from
`core/geo.haversine_mi`. There is no climb, descent or wind model: this is a demo
estimate, and the UI shows it as an ETA, not a guarantee.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from skycheck.contracts import FlightSegmentTiming
from skycheck.core import thresholds as th
from skycheck.core.geo import Coordinate, haversine_mi


@dataclass(frozen=True)
class Leg:
    """One segment flown in one direction. Coordinates are (lon, lat) like GeoJSON."""

    segment_id: str
    start: Coordinate
    end: Coordinate


def leg_length_mi(leg: Leg) -> float:
    return haversine_mi(leg.start, leg.end)


def _check_speed(cruise_mph: float) -> None:
    if (
        isinstance(cruise_mph, bool)
        or not math.isfinite(cruise_mph)
        or not th.CRUISE_MPH_MIN.value <= cruise_mph <= th.CRUISE_MPH_MAX.value
    ):
        raise ValueError(
            f"cruise speed {cruise_mph!r} mph is outside "
            f"{th.CRUISE_MPH_MIN.value:g}..{th.CRUISE_MPH_MAX.value:g} ({th.CRUISE_MPH_MIN.source})"
        )


def leg_duration(leg: Leg, cruise_mph: float) -> timedelta:
    """Time on a leg at a constant speed. A speed outside 120..200 mph is rejected, so a
    bad value can never produce a plausible-looking ETA."""
    _check_speed(cruise_mph)
    return timedelta(hours=leg_length_mi(leg) / cruise_mph)


def flight_timings(
    departure_at: datetime, legs: Sequence[Leg], cruise_mph: float
) -> list[FlightSegmentTiming]:
    """Enter and exit time of each leg, in flight order; each leg starts when the last ends."""
    if departure_at.tzinfo is None or departure_at.utcoffset() is None:
        raise ValueError("departure_at must be timezone-aware")
    if not legs:
        raise ValueError("a flight needs at least one leg")
    _check_speed(cruise_mph)
    out: list[FlightSegmentTiming] = []
    t = departure_at
    for leg in legs:
        end = t + leg_duration(leg, cruise_mph)
        out.append(FlightSegmentTiming(segment_id=leg.segment_id, enter_at=t, exit_at=end))
        t = end
    return out


def arrival_at(timings: Sequence[FlightSegmentTiming]) -> datetime:
    if not timings:
        raise ValueError("no timings")
    return timings[-1].exit_at
