"""CWA and G-AIRMET records -> `HazardArea` (storm-cell layer and the TS-within-20-mi rule).

Pure and clock-free: "now" is the `valid_at` the caller passes. No colors here; `core/rules.py`
decides what a hazard means for a segment.

Formats (docs/data-sources.md):
- G-AIRMET (GeoJSON): `properties.hazard` (IFR, MT_OBSC, TURB-HI, TURB-LO, ICE, LLWS, SFC_WND,
  FZLVL, M_FZLVL), `issueTime`, `validTime` (ISO) and `forecast` (hours). Each feature is a
  snapshot valid AT `validTime`; snapshots come every 3 h, so one stands until the next one:
  in force on [validTime, validTime + 3 h). FZLVL / M_FZLVL are level LINES, not areas, and
  are ignored on purpose.
- CWA (GeoJSON): property names are still UNVERIFIED (none was active when we recorded).
  The parser accepts `hazard` plus `validTimeFrom` / `validTimeTo` as epoch seconds or ISO. A
  CWA with no hazard name is treated as `ts` (we only ask for `hazard=ts`); one with no times
  counts as in force. Both choices only make the result more cautious.

Fail-safe: a CWA/G-AIRMET record we cannot turn into a polygon is reported in `problems`, and
the cycle then treats that FEED as failed (red NO_DATA). It is never silently dropped, because a
dropped storm polygon would look like "no storm".
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from skycheck.contracts import HazardArea
from skycheck.ingest.aviationweather import BBOX, to_dt
from skycheck.ingest.source import RawRecord

GAIRMET_SNAPSHOT_SPAN = timedelta(hours=3)
BBOX_MARGIN_DEG = 0.5
LINE_ONLY_HAZARDS = frozenset({"fzlvl", "m_fzlvl"})  # level lines, not areas

_TS_WORDS = ("ts", "tstm", "thunderstorm", "thunderstorms", "convective", "tsra")


def normalize_hazard(raw: str) -> str:
    """ts (thunderstorm/convective), ifr (IFR, MT_OBSC), turb, ice; anything else lowercase."""
    h = raw.strip().lower()
    if h in _TS_WORDS or h.startswith("tstm") or "thunder" in h or "convective" in h:
        return "ts"
    if h in ("ifr", "mt_obsc", "mtn_obsc"):
        return "ifr"
    if h.startswith("turb"):
        return "turb"
    if h in ("ice", "icing"):
        return "ice"
    return h


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _ring_points(ring: Any) -> list[tuple[float, float]] | None:
    if not isinstance(ring, list) or len(ring) < 4:
        return None
    pts: list[tuple[float, float]] = []
    for p in ring:
        if not (isinstance(p, list) and len(p) >= 2 and _is_num(p[0]) and _is_num(p[1])):
            return None
        pts.append((float(p[0]), float(p[1])))
    return pts


def polygon_points(geometry: Any) -> list[tuple[float, float]] | None:
    """All (lon, lat) vertices of a valid Polygon/MultiPolygon, else None."""
    if not isinstance(geometry, dict):
        return None
    kind, coords = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        polys = [coords]
    elif kind == "MultiPolygon" and isinstance(coords, list):
        polys = coords
    else:
        return None
    out: list[tuple[float, float]] = []
    for poly in polys:
        if not isinstance(poly, list) or not poly:
            return None
        for ring in poly:
            pts = _ring_points(ring)
            if pts is None:
                return None
            out.extend(pts)
    return out or None


def near_corridor(points: list[tuple[float, float]]) -> bool:
    """Polygon bounding box overlaps the corridor box plus a margin (rough on purpose)."""
    south, west, north, east = BBOX
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    return not (
        max(lats) < south - BBOX_MARGIN_DEG
        or min(lats) > north + BBOX_MARGIN_DEG
        or max(lons) < west - BBOX_MARGIN_DEG
        or min(lons) > east + BBOX_MARGIN_DEG
    )


@dataclass(frozen=True)
class HazardParse:
    areas: list[HazardArea] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _area_id(rec: RawRecord) -> str:
    return rec.ref.split(":", 1)[1].replace(":", "-")


def _parse_one(rec: RawRecord) -> tuple[HazardArea | None, str | None]:
    """(area, None) | (None, None) for an intentional skip | (None, problem)."""
    try:
        feature = json.loads(rec.payload)
    except json.JSONDecodeError:
        return None, f"{rec.ref}: payload is not JSON"
    if not isinstance(feature, dict) or not isinstance(feature.get("properties"), dict):
        return None, f"{rec.ref}: not a GeoJSON feature"
    props: dict[str, Any] = feature["properties"]
    raw_hazard = props.get("hazard")
    if rec.feed == "cwa":
        hazard = normalize_hazard(raw_hazard) if isinstance(raw_hazard, str) else "ts"
        start = to_dt(props.get("validTimeFrom"))
        end = to_dt(props.get("validTimeTo"))
    else:
        if not isinstance(raw_hazard, str):
            return None, f"{rec.ref}: G-AIRMET without a hazard"
        hazard = normalize_hazard(raw_hazard)
        start = to_dt(props.get("validTime"))
        if start is None:
            return None, f"{rec.ref}: G-AIRMET without validTime"
        end = start + GAIRMET_SNAPSHOT_SPAN
        if hazard in LINE_ONLY_HAZARDS:
            return None, None
    geometry = feature.get("geometry")
    if polygon_points(geometry) is None:
        return None, f"{rec.ref}: geometry is not a valid polygon"
    area = HazardArea(
        id=_area_id(rec),
        feed=rec.feed,  # type: ignore[arg-type]  # cwa | gairmet only (caller filters)
        hazard=hazard,
        geometry=geometry,
        valid_from=start,
        valid_to=end,
        raw_ref=rec.ref,
    )
    return area, None


def in_force(area: HazardArea, valid_at: datetime) -> bool:
    if area.valid_from is not None and valid_at < area.valid_from:
        return False
    if area.valid_to is None:
        return True
    # G-AIRMET snapshots are half-open ([t, t+3h)); a CWA's end time is inclusive.
    return valid_at < area.valid_to if area.feed == "gairmet" else valid_at <= area.valid_to


def parse_hazards(records: list[RawRecord], valid_at: datetime) -> HazardParse:
    """Areas in force at `valid_at` that roughly intersect the corridor, plus problems."""
    areas: list[HazardArea] = []
    problems: list[str] = []
    for rec in records:
        if rec.feed not in ("cwa", "gairmet"):
            continue
        area, problem = _parse_one(rec)
        if problem:
            problems.append(problem)
        if area is None:
            continue
        pts = polygon_points(area.geometry)
        if pts is None or not near_corridor(pts) or not in_force(area, valid_at):
            continue
        areas.append(area)
    return HazardParse(areas=areas, problems=problems)
