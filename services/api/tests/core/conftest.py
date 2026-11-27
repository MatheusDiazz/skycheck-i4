"""Shared builders for core tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from skycheck.contracts import HazardArea, StationObs
from skycheck.core.rules import SegmentInputs

T0 = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)

# LAL-TPA, roughly along 27.98 N (GeoJSON order: lon, lat)
LINE: list[tuple[float, float]] = [(-82.53325, 27.97547), (-82.019, 27.98764)]
COORDS: dict[str, tuple[float, float]] = {
    "KTPA": (27.97547, -82.53325),
    "KLAL": (27.98764, -82.019),
}


def obs(
    icao: str = "KLAL",
    *,
    vis: float | None = 10,
    ceil: int | None = None,
    sky: bool = True,
    wx: list[str] | None = None,
    age_min: float = 10,
    missing: bool = False,
    at: datetime = T0,
) -> StationObs:
    return StationObs(
        icao=icao,
        missing=missing,
        observed_at=None if missing else at - timedelta(minutes=age_min),
        visibility_mi=vis,
        ceiling_ft=ceil,
        sky_reported=sky,
        present_weather=wx or [],
    )


def inputs(**kw: Any) -> SegmentInputs:
    base: dict[str, Any] = {
        "segment_id": "LAL-TPA",
        "valid_at": T0,
        "stations": ["KLAL", "KTPA"],
        "borrowed_station": False,
        "obs_by_icao": {"KLAL": obs("KLAL"), "KTPA": obs("KTPA")},
        "station_coords": dict(COORDS),
        "line": LINE,
        "p_below_limits": 0.05,
    }
    base.update(kw)
    return SegmentInputs(**base)


def square(lat: float, lon: float, half_deg: float = 0.05) -> dict[str, Any]:
    ring = [
        [lon - half_deg, lat - half_deg],
        [lon + half_deg, lat - half_deg],
        [lon + half_deg, lat + half_deg],
        [lon - half_deg, lat + half_deg],
        [lon - half_deg, lat - half_deg],
    ]
    return {"type": "Polygon", "coordinates": [ring]}


def hazard(geometry: dict[str, Any], *, kind: str = "ts", hid: str = "ZJX-101") -> HazardArea:
    return HazardArea(id=hid, feed="cwa", hazard=kind, geometry=geometry)
