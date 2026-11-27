"""SIM flight schedule: a seeded, deterministic day of air-taxi flights (safety rule 8).

Everything produced here is simulated; the cycle turns each `PlannedFlight` into a `Flight`
with `sim=True`. Same date + same corridor data = the same flights, byte for byte (the seed is
a SHA-256 of the date string, never Python's salted `hash()`).

Sizing: `thresholds.SIM_FLIGHTS_PER_DAY` flights, split across the 4 routes in proportion to
the FDOT plan's 2027 all-purpose AAM demand for the county pair each route serves (p.39 table,
high scenario), each route flown in both directions. See docs/decisions/0005-sim-schedule.md.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from skycheck.contracts import FlightSegmentTiming
from skycheck.core import thresholds as th
from skycheck.core.timing import polyline_length_mi, segment_timings

# The demo day (ADR 0001): the storm reaches Lakeland ~18:30Z.
DEMO_DAY = "2026-06-18"
# SIM Tampa -> Orlando departures pinned on the demo day (UTC), so the demo script works:
# 17:40Z = 1:40 p.m. EDT (step 3), plus a later one at 18:10Z.
DEMO_PINS: tuple[tuple[str, int, int], ...] = (("ORL-TPA", 17, 40), ("ORL-TPA", 18, 10))

# 2027 all-purpose AAM trips, FDOT plan p.39 table, high scenario (thousands per year), for
# the county pair behind each route. ORL-TPA is bounded by its smaller leg (Hillsborough-Polk).
ROUTE_DEMAND_K: dict[str, float] = {
    "ORL-TPA": 215.0,  # Hillsborough <-> Polk <-> Orange (smaller leg)
    "ORL-STX": 229.0,  # Polk <-> Orange
    "TPA-STX": 215.0,  # Hillsborough <-> Polk
    "ORL-SPC": 38.0,  # Orange <-> Brevard
}

# Local-time demand shape: business peaks. Weight per departure hour 12Z..01Z (8 a.m.-9 p.m. EDT).
HOUR_WEIGHTS: tuple[int, ...] = (4, 4, 3, 2, 2, 2, 2, 3, 4, 4, 3, 2, 1, 1)
DAY_START_HOUR_Z = 12
SPEEDS_MPH: tuple[int, ...] = tuple(range(120, 201, 10))  # FDOT plan p.3
ALTITUDES_FT: tuple[int, ...] = tuple(range(1000, 3001, 500))  # FDOT plan p.3
ID_BASE = 101  # SIM-101 ... (SIM-1xx)
SIM_DAY_ROLLOVER = timedelta(hours=2)  # the day runs 12Z -> 02Z next day


@dataclass(frozen=True)
class RouteDef:
    route_id: str
    segments: tuple[str, ...]  # forward order (origin -> destination)
    forward: tuple[bool, ...]  # True = segment a->b is flown in this order


@dataclass(frozen=True)
class Corridor:
    routes: dict[str, RouteDef]
    segment_length_mi: dict[str, float]


@dataclass(frozen=True)
class PlannedFlight:
    """A SIM flight before its colors are known (the cycle adds status and state)."""

    id: str
    route_id: str
    reverse: bool  # True = flown destination -> origin (e.g. TPA -> ORL on route ORL-TPA)
    departure_at: datetime
    cruise_mph: float
    cruise_alt_ft: int
    timings: tuple[FlightSegmentTiming, ...]


def load_corridor(data_dir: Path) -> Corridor:
    folder = data_dir / "corridor"
    seg_doc = json.loads((folder / "segments.geojson").read_text())
    lengths = {
        f["properties"]["id"]: polyline_length_mi([(float(x), float(y)) for x, y in coords])
        for f in seg_doc["features"]
        for coords in [f["geometry"]["coordinates"]]
    }
    route_doc = json.loads((folder / "routes.geojson").read_text())
    routes: dict[str, RouteDef] = {}
    for f in route_doc["features"]:
        p = f["properties"]
        segs = tuple(s["id"] for s in p["segments"])
        missing = [s for s in segs if s not in lengths]
        if missing:
            raise ValueError(f"route {p['id']} uses unknown segments {missing}")
        routes[p["id"]] = RouteDef(p["id"], segs, tuple(bool(s["forward"]) for s in p["segments"]))
    return Corridor(routes=routes, segment_length_mi=lengths)


def sim_day(now: datetime) -> date:
    """Which SIM day `now` belongs to: the day (12Z -> 02Z next day) runs until 02:00Z."""
    return (now.astimezone(UTC) - SIM_DAY_ROLLOVER).date()


def seed_for(day: str) -> int:
    return int.from_bytes(
        hashlib.sha256(f"skycheck-sim-schedule:{day}".encode()).digest()[:8], "big"
    )


def route_counts(total: int, demand: dict[str, float]) -> dict[str, int]:
    """Largest-remainder split of `total` flights in proportion to demand (sums to total)."""
    whole = sum(demand.values())
    exact = {r: total * d / whole for r, d in demand.items()}
    counts = {r: int(x) for r, x in exact.items()}
    left = total - sum(counts.values())
    for r in sorted(exact, key=lambda r: (-(exact[r] - counts[r]), r))[:left]:
        counts[r] += 1
    return counts


def _timings(
    corridor: Corridor, route: RouteDef, reverse: bool, departure_at: datetime, mph: float
) -> tuple[FlightSegmentTiming, ...]:
    ids = list(reversed(route.segments)) if reverse else list(route.segments)
    return tuple(
        segment_timings([(s, corridor.segment_length_mi[s]) for s in ids], departure_at, mph)
    )


def build_schedule(
    day: str, corridor: Corridor, *, total: int | None = None
) -> list[PlannedFlight]:
    """The SIM flights of `day` (ISO date), sorted by departure, ids SIM-101, SIM-102, ..."""
    n = int(total if total is not None else th.SIM_FLIGHTS_PER_DAY.value)
    if not 0 < n <= 99:
        raise ValueError("SIM flights per day must be 1..99 (ids are SIM-1xx)")
    d0 = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(hours=DAY_START_HOUR_Z)
    rng = random.Random(seed_for(day))  # noqa: S311 - a simulation, not security
    demand = {r: ROUTE_DEMAND_K.get(r, 0.0) for r in sorted(corridor.routes)}
    demand = {r: v for r, v in demand.items() if v > 0}
    if not demand:
        raise ValueError("no route has a demand figure")
    counts = route_counts(n, demand)

    drafts: list[tuple[datetime, str, bool]] = []  # (departure, route, reverse)
    pins = list(DEMO_PINS) if day == DEMO_DAY else []
    for route_id in sorted(counts):
        mine = [p for p in pins if p[0] == route_id]
        for _, hh, mm in mine:  # pinned flights are TPA -> ORL style: the reverse direction
            drafts.append(
                (
                    datetime.fromisoformat(day).replace(tzinfo=UTC, hour=hh, minute=mm),
                    route_id,
                    True,
                )
            )
        for i in range(max(0, counts[route_id] - len(mine))):
            hour = rng.choices(range(len(HOUR_WEIGHTS)), weights=HOUR_WEIGHTS)[0]
            minute = rng.randrange(0, 60, 5)
            drafts.append((d0 + timedelta(hours=hour, minutes=minute), route_id, i % 2 == 1))
    drafts.sort(key=lambda t: (t[0], t[1], t[2]))

    out: list[PlannedFlight] = []
    for i, (dep, route_id, reverse) in enumerate(drafts):
        mph = float(rng.choice(SPEEDS_MPH))
        alt = int(rng.choice(ALTITUDES_FT))
        out.append(
            PlannedFlight(
                id=f"SIM-{ID_BASE + i}",
                route_id=route_id,
                reverse=reverse,
                departure_at=dep,
                cruise_mph=mph,
                cruise_alt_ft=alt,
                timings=_timings(corridor, corridor.routes[route_id], reverse, dep, mph),
            )
        )
    return out
