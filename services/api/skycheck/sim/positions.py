"""Where a SIM air taxi is at a given time, from its schedule (safety rule 8: always sim=true).

Pure: interpolates along the corridor segment lines using the flight's own enter/exit times.
These are scheduled positions, not observations; the traffic layer labels them `SIM`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from skycheck.contracts import TrackPoint, TrafficTrack
from skycheck.core.geo import haversine_mi
from skycheck.sim.schedule import Corridor, PlannedFlight

SIM_SOURCE = "SkyCheck SIM schedule"
LonLat = tuple[float, float]


def point_along(line: Sequence[LonLat], fraction: float) -> LonLat:
    """(lon, lat) at `fraction` (0..1) of a polyline's great-circle length."""
    if len(line) < 2:
        raise ValueError("a polyline needs at least two points")
    f = min(1.0, max(0.0, fraction))
    legs = [haversine_mi(a[1], a[0], b[1], b[0]) for a, b in zip(line[:-1], line[1:], strict=True)]
    want = f * sum(legs)
    for i, n in enumerate(legs):
        if want <= n or i == len(legs) - 1:
            a, b = line[i], line[i + 1]
            g = 0.0 if n == 0 else min(1.0, want / n)
            return (a[0] + (b[0] - a[0]) * g, a[1] + (b[1] - a[1]) * g)
        want -= n
    raise AssertionError("unreachable")  # pragma: no cover


def _flown_a_to_b(corridor: Corridor, flight: PlannedFlight, index: int) -> bool:
    """Is timing `index` flown from the segment's first ident to its second?"""
    route = corridor.routes[flight.route_id]
    n = len(route.segments)
    route_index = n - 1 - index if flight.reverse else index
    forward = route.forward[route_index]
    return (not forward) if flight.reverse else forward


def sim_position(
    flight: PlannedFlight,
    corridor: Corridor,
    lines: Mapping[str, Sequence[LonLat]],
    at: datetime,
) -> TrackPoint | None:
    """The flight's scheduled position at `at`, or None when it is not airborne then."""
    for i, tm in enumerate(flight.timings):
        if tm.enter_at <= at < tm.exit_at:
            line = list(lines[tm.segment_id])
            if not _flown_a_to_b(corridor, flight, i):
                line.reverse()
            span = (tm.exit_at - tm.enter_at).total_seconds()
            f = 0.0 if span <= 0 else (at - tm.enter_at).total_seconds() / span
            lon, lat = point_along(line, f)
            return TrackPoint(lat=lat, lon=lon, alt_ft=float(flight.cruise_alt_ft), t=at)
    return None


def sim_tracks(
    flights: Sequence[PlannedFlight],
    corridor: Corridor,
    lines: Mapping[str, Sequence[LonLat]],
    at: datetime,
) -> list[TrafficTrack]:
    """One `sim=True` track per SIM flight airborne at `at`, in flight-id order."""
    out: list[TrafficTrack] = []
    for fl in sorted(flights, key=lambda f: f.id):
        p = sim_position(fl, corridor, lines, at)
        if p is not None:
            out.append(
                TrafficTrack(
                    icao24=fl.id,
                    callsign=fl.id,
                    sim=True,
                    positions=[p],
                    predicted=[],
                    source=SIM_SOURCE,
                    observed_at=at,
                )
            )
    return out
