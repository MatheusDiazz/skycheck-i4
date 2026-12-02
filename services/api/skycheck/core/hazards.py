"""Thunderstorm evidence near a segment: distance only, never a color (safety rule 1).

Pure and deterministic: no I/O, no wall clock. The cycle passes the parsed inputs and
`core/rules.proximity_hits` turns the result into `TS_WITHIN_20` or `NO_DATA`.

Thunderstorm sources (ADR 0007):
  - **CWA** features. The worker requests `cwa?hazard=ts`, so every returned feature is
    treated as a thunderstorm area. A feature's own `hazard` field is never used to
    drop it (property names are UNVERIFIED; counting more is the cautious side).
  - **METAR present weather**: any corridor station reporting TS or VCTS, measured from
    the station point to the segment line.
  - **G-AIRMET has no thunderstorm hazard** (docs/data-sources.md), so it is not a TS
    source. Its feed health still reds every segment through `core/freshness.py`.

Fail closed: if the CWA feed is not usable, the segment line is unknown, a CWA feature
cannot be measured, or a station reporting TS has no known location, the result is
`checked=False` and the rules add red NO_DATA. Nothing here can make a segment greener.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from skycheck.contracts import RuleHit, StationObs
from skycheck.core import thresholds as th
from skycheck.core.geo import (
    Coordinate,
    GeometryError,
    geometry_to_polyline_mi,
    point_to_polyline_mi,
)

# CWA end-of-validity keys we accept. The CWA schema is UNVERIFIED: a feature with
# none of these (or an unparseable value) is kept, never dropped.
_CWA_END_KEYS = ("validTimeTo", "validTimeEnd", "expireTime")


@dataclass(frozen=True)
class ThunderstormCheck:
    """`checked=False` means coverage is incomplete (-> NO_DATA, see `problem_hits`).
    `distance_mi` is the nearest evidence that WAS measured, kept even when coverage is
    incomplete so a known storm still shows its real reason. `distance_mi=None` with
    `checked=True` means the check ran and found no thunderstorm anywhere."""

    checked: bool
    distance_mi: float | None
    nearest: str | None  # raw_ref / label of the nearest evidence, for the message
    problems: tuple[str, ...] = ()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.utcoffset() is not None else None


def cwa_expired(properties: Mapping[str, Any], *, at: datetime) -> bool:
    """True only when EVERY parseable end time is strictly before `at` (the latest end
    wins, e.g. after an amendment). No parseable end time -> kept."""
    ends = [t for t in (_parse_time(properties.get(k)) for k in _CWA_END_KEYS) if t is not None]
    return bool(ends) and max(ends) < at


def has_thunderstorm(obs: StationObs) -> bool:
    return any("TS" in code.upper() for code in obs.present_weather)


def thunderstorm_distance(
    line: Sequence[Coordinate] | None,
    *,
    cwa_features: Sequence[tuple[str, object]] | None,
    stations: Sequence[StationObs],
    station_locations: Mapping[str, Coordinate],
    at: datetime,
) -> ThunderstormCheck:
    """Nearest thunderstorm evidence to the segment polyline, in statute miles.

    `cwa_features` is `None` when the CWA feed failed (coverage unknown), otherwise a list
    of `(raw_ref, parsed GeoJSON feature)`. An empty list means "no CWA issued".
    `stations` are every corridor station's latest observation; missing ones carry no TS
    evidence here (assigned-station gaps are NO_DATA in `core/freshness.py`).
    """
    if at.utcoffset() is None:
        raise ValueError("at must be timezone-aware")
    problems: list[str] = []
    if line is None:
        problems.append("segment geometry is unknown")
    if cwa_features is None:
        problems.append("CWA thunderstorm areas are unavailable")
    if problems:
        return ThunderstormCheck(False, None, None, tuple(problems))
    assert line is not None and cwa_features is not None  # narrowed above

    best: tuple[float, str] | None = None

    def consider(distance: float, label: str) -> None:
        nonlocal best
        if best is None or (distance, label) < best:
            best = (distance, label)

    for ref, feature in cwa_features:
        try:
            if not isinstance(feature, Mapping):
                raise GeometryError("feature must be an object")
            props = feature.get("properties")
            props = props if isinstance(props, Mapping) else {}
            if cwa_expired(props, at=at):
                continue
            geometry = feature.get("geometry")
            if not isinstance(geometry, Mapping):
                raise GeometryError("feature has no geometry")
            consider(geometry_to_polyline_mi(geometry, line), ref)
        except (GeometryError, TypeError, ValueError) as exc:
            problems.append(f"CWA {ref} cannot be measured: {exc}")

    for obs in stations:
        if obs.missing or not has_thunderstorm(obs):
            continue
        location = station_locations.get(obs.icao)
        if location is None:
            problems.append(f"{obs.icao} reports thunderstorm but has no known location")
            continue
        try:
            consider(point_to_polyline_mi(location, line), obs.raw_ref or f"METAR {obs.icao}")
        except GeometryError as exc:
            problems.append(f"{obs.icao} location cannot be measured: {exc}")

    found: tuple[float, str] | None = best
    distance = None if found is None else round(found[0], 3)
    nearest = None if found is None else found[1]
    return ThunderstormCheck(not problems, distance, nearest, tuple(problems))


def problem_hits(check: ThunderstormCheck) -> list[RuleHit]:
    """One red NO_DATA per coverage problem. Empty only when the check is complete."""
    if check.checked and not check.problems:
        return []
    reasons = check.problems or ("thunderstorm coverage is incomplete",)
    return [
        RuleHit(
            rule_id="NO_DATA",
            color="red",
            message=f"thunderstorm check incomplete: {reason}",
            threshold_source=th.SPEC,
        )
        for reason in reasons
    ]
