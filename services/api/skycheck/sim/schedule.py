"""SIM flight schedule: a seeded, deterministic day of `SIM-1xx` flights (AGENTS.md §1 rule 8).

The same local day always gives the same flights: the seed is the day itself. Every flight
is `sim=True`. The count is a TEAM DEMO SETTING sized from the FDOT plan's demand (ADR 0008).
Routes, segment order and direction come from `data/corridor/routes.geojson`; positions from
`waypoints.json`. A route that cannot be built is skipped loudly by the caller, never
invented here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from skycheck.contracts import Flight, SegmentStatus
from skycheck.core import thresholds as th
from skycheck.core.flight_status import PBelowAt, flight_color, flight_state
from skycheck.core.geo import Coordinate
from skycheck.core.timing import Leg, flight_timings

LOG = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo("America/New_York")
FIRST_ID = 101  # SIM-101, SIM-102, ...

ROUTE_WEIGHTS = th.DEMO_ROUTE_WEIGHTS  # TEAM DEMO SETTING (ADR 0008)


def local_day(at: datetime) -> date:
    """The America/New_York calendar day of an instant (the schedule's seed)."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("a timezone-aware time is required")
    return at.astimezone(LOCAL_TZ).date()


def load_routes(data_dir: Path) -> dict[str, list[Leg]]:
    """route id -> its legs in flight order and direction, from the committed GeoJSON.

    `forward: true` flies the segment from its first ident to its second (alphabetical)."""
    corridor = data_dir / "corridor"
    points: dict[str, Coordinate] = {
        str(w["ident"]): (float(w["lon"]), float(w["lat"]))
        for w in json.loads((corridor / "waypoints.json").read_text())["waypoints"]
    }
    ends: dict[str, tuple[str, str]] = {}
    for feat in json.loads((corridor / "segments.geojson").read_text())["features"]:
        p = feat["properties"]
        ends[str(p["id"])] = (str(p["a"]), str(p["b"]))
    routes: dict[str, list[Leg]] = {}
    for feat in json.loads((corridor / "routes.geojson").read_text())["features"]:
        p = feat["properties"]
        legs: list[Leg] = []
        for seg in p["segments"]:
            a, b = ends[str(seg["id"])]
            first, second = (a, b) if seg["forward"] else (b, a)
            legs.append(Leg(str(seg["id"]), points[first], points[second]))
        for prev, nxt in zip(legs, legs[1:], strict=False):
            if prev.end != nxt.start:
                raise ValueError(
                    f"route {p['id']}: {prev.segment_id} does not connect to {nxt.segment_id}"
                )
        routes[str(p["id"])] = legs
    return routes


@dataclass(frozen=True)
class Scheduled:
    """A flight before any weather is attached."""

    number: int
    route_id: str
    departure_at: datetime  # UTC
    cruise_mph: float
    cruise_alt_ft: int


def _rng(day: date) -> random.Random:
    digest = hashlib.sha256(f"skycheck-sim-schedule:{day.isoformat()}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))  # noqa: S311 (a seeded sim, not security)


def schedule_day(day: date, route_ids: Sequence[str] | None = None) -> list[Scheduled]:
    """The day's flights in departure order. Deterministic for `day`.

    Departures are spread evenly over the local operating window with a jitter inside each
    slot; the route, speed (120..200 mph, 5 mph steps) and altitude (1,000..3,000 ft, 100 ft
    steps) are drawn from a generator seeded by the day."""
    rng = _rng(day)
    weights = {r: w for r, w in ROUTE_WEIGHTS.items() if route_ids is None or r in route_ids}
    if not weights:
        return []
    names = sorted(weights)
    count = int(th.DEMO_FLIGHTS_PER_DAY.value)
    start = datetime.combine(day, time(int(th.DEMO_FIRST_DEPARTURE_HOUR.value)), tzinfo=LOCAL_TZ)
    end = datetime.combine(day, time(int(th.DEMO_LAST_DEPARTURE_HOUR.value)), tzinfo=LOCAL_TZ)
    slot_min = (end - start).total_seconds() / 60 / count
    mph_lo, mph_hi = int(th.CRUISE_MPH_MIN.value), int(th.CRUISE_MPH_MAX.value)
    alt_lo, alt_hi = int(th.CRUISE_ALT_MIN.value), int(th.CRUISE_ALT_MAX.value)
    drawn: list[tuple[datetime, str, float, int]] = []
    for i in range(count):
        minute = round((i + rng.uniform(0.1, 0.9)) * slot_min)
        dep = (start + timedelta(minutes=minute)).astimezone(UTC)
        route = rng.choices(names, weights=[weights[n] for n in names])[0]
        mph = float(rng.randrange(mph_lo, mph_hi + 1, 5))
        alt = rng.randrange(alt_lo, alt_hi + 1, 100)
        drawn.append((dep, route, mph, alt))
    drawn.sort(key=lambda d: d[0])
    return [
        Scheduled(FIRST_ID + n, route, dep, mph, alt)
        for n, (dep, route, mph, alt) in enumerate(drawn)
    ]


def build_flight(
    item: Scheduled,
    legs: Sequence[Leg] | None,
    statuses: Sequence[SegmentStatus],
    now: datetime,
    p_below_at: PBelowAt | None = None,
) -> Flight:
    """One `Flight` with its color computed at its own segment ETAs.

    If the timing or color computation raises (or the route is unknown), the flight is
    still returned, red, with no timings: a failure is never a dropped flight (rule 2)."""
    base = {
        "id": f"SIM-{item.number}",
        "route_id": item.route_id,
        "departure_at": item.departure_at,
        "cruise_mph": item.cruise_mph,
        "cruise_alt_ft": item.cruise_alt_ft,
    }
    try:
        if not legs:
            raise ValueError(f"unknown route {item.route_id}")
        timings = flight_timings(item.departure_at, legs, item.cruise_mph)
        return Flight(
            **base,
            timings=timings,
            status=flight_color(timings, statuses, p_below_at),
            state=flight_state("scheduled", timings, now),
        )
    except Exception:
        LOG.exception("flight %s failed; serving it red", base["id"])
        return Flight(**base, timings=[], status="red", state="scheduled")


def build_flights(
    now: datetime,
    routes: Mapping[str, Sequence[Leg]],
    statuses: Sequence[SegmentStatus],
    p_below_at: PBelowAt | None = None,
) -> list[Flight]:
    """The local day's flights at `now`, in departure order. A scheduled route that is not
    in `routes` still yields its flights, red (never silently dropped)."""
    return [
        build_flight(item, routes.get(item.route_id), statuses, now, p_below_at)
        for item in schedule_day(local_day(now))
    ]
