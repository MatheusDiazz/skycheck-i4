"""Pure geometry helpers (statute miles). No network, no shapely.

Conventions:
  - Function arguments named `lat, lon` are degrees in that order.
  - Lines and polygons follow GeoJSON order: sequences of `(lon, lat)`.

Distances are haversine on a sphere. Point-to-leg distances find the closest point on the leg
in a local equirectangular projection centred on the query point, then measure the haversine
distance to it. Across the I-4 corridor (legs under ~100 mi at ~28 deg N) the error is far below
the 1-mi resolution any rule here uses.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

EARTH_RADIUS_MI = 3958.7613  # mean Earth radius (IUGG), statute miles

LonLat = tuple[float, float]
LatLon = tuple[float, float]


def haversine_mi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in statute miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MI * math.asin(min(1.0, math.sqrt(a)))


def destination_point(lat: float, lon: float, bearing_deg: float, dist_mi: float) -> LatLon:
    """Point reached from (lat, lon) after `dist_mi` on initial bearing `bearing_deg`.

    Returns (lat, lon). Used for straight-line dead reckoning of traffic.
    """
    d = dist_mi / EARTH_RADIUS_MI
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(
        math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2)
    )
    lon2 = (math.degrees(l2) + 540.0) % 360.0 - 180.0
    return math.degrees(p2), lon2


def _point_to_leg_mi(lat: float, lon: float, a: LonLat, b: LonLat) -> float:
    """Distance from (lat, lon) to the leg a-b, both ends (lon, lat)."""
    k = math.cos(math.radians(lat))
    ax, ay = (a[0] - lon) * k, a[1] - lat
    bx, by = (b[0] - lon) * k, b[1] - lat
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
    c_lon = a[0] + t * (b[0] - a[0])
    c_lat = a[1] + t * (b[1] - a[1])
    return haversine_mi(lat, lon, c_lat, c_lon)


def _coords(line: Sequence[Sequence[float]]) -> list[LonLat]:
    pts = [(float(p[0]), float(p[1])) for p in line]
    if not pts:
        raise ValueError("empty line")
    for x, y in pts:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("non-finite coordinate")
    return pts


def point_to_polyline_mi(lat: float, lon: float, line: Sequence[Sequence[float]]) -> float:
    """Distance from (lat, lon) to the nearest point on any leg of `line` ((lon, lat) points)."""
    pts = _coords(line)
    if len(pts) == 1:
        return haversine_mi(lat, lon, pts[0][1], pts[0][0])
    return min(_point_to_leg_mi(lat, lon, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


# ------------------------------------------------------------------ polygons
def _rings_of(geometry: dict[str, Any]) -> list[list[list[LonLat]]]:
    """Polygons as lists of rings (outer first, then holes)."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype == "Polygon":
        polys = [coords]
    elif gtype == "MultiPolygon":
        polys = list(coords or [])
    else:
        raise ValueError(f"unsupported geometry type {gtype!r}")
    out: list[list[list[LonLat]]] = []
    for poly in polys:
        rings = [_coords(r) for r in (poly or [])]
        if not rings or len(rings[0]) < 3:
            raise ValueError("polygon needs an outer ring with at least 3 points")
        out.append(rings)
    if not out:
        raise ValueError("empty geometry")
    return out


def _in_ring(x: float, y: float, ring: Sequence[LonLat]) -> bool:
    """Even-odd ray cast (planar lon/lat; fine at corridor scale)."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _in_polygon(x: float, y: float, rings: Sequence[Sequence[LonLat]]) -> bool:
    return _in_ring(x, y, rings[0]) and not any(_in_ring(x, y, h) for h in rings[1:])


def _orient(p: LonLat, q: LonLat, r: LonLat) -> float:
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])


def _on_seg(p: LonLat, q: LonLat, r: LonLat) -> bool:
    return min(p[0], r[0]) <= q[0] <= max(p[0], r[0]) and min(p[1], r[1]) <= q[1] <= max(p[1], r[1])


def _legs_cross(p1: LonLat, p2: LonLat, q1: LonLat, q2: LonLat) -> bool:
    """Planar segment intersection (affine-invariant, so raw lon/lat is fine)."""
    d1, d2 = _orient(q1, q2, p1), _orient(q1, q2, p2)
    d3, d4 = _orient(p1, p2, q1), _orient(p1, p2, q2)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 and d2 and d3 and d4:
        return True
    return (
        (d1 == 0 and _on_seg(q1, p1, q2))
        or (d2 == 0 and _on_seg(q1, p2, q2))
        or (d3 == 0 and _on_seg(p1, q1, p2))
        or (d4 == 0 and _on_seg(p1, q2, p2))
    )


def _legs(pts: Sequence[LonLat]) -> list[tuple[LonLat, LonLat]]:
    if len(pts) == 1:
        return [(pts[0], pts[0])]
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def _ring_legs(ring: Sequence[LonLat]) -> list[tuple[LonLat, LonLat]]:
    closed = list(ring) if ring[0] == ring[-1] else [*ring, ring[0]]
    return _legs(closed)


def polygon_distance_mi(geometry: dict[str, Any], line: Sequence[Sequence[float]]) -> float:
    """Shortest distance between a GeoJSON Polygon/MultiPolygon and a (lon, lat) polyline.

    0 when the line touches, crosses or lies inside the polygon. Raises ValueError on a
    geometry it cannot read (the caller fails safe: red NO_DATA).
    """
    pts = _coords(line)
    line_legs = _legs(pts)
    best = math.inf
    for rings in _rings_of(geometry):
        if any(_in_polygon(x, y, rings) for x, y in pts):
            return 0.0
        for ring in rings:
            for e1, e2 in _ring_legs(ring):
                for l1, l2 in line_legs:
                    if _legs_cross(l1, l2, e1, e2):
                        return 0.0
            # Disjoint planar segments: the minimum is at an endpoint of one of them.
            for x, y in pts:
                for e1, e2 in _ring_legs(ring):
                    best = min(best, _point_to_leg_mi(y, x, e1, e2))
            for x, y in ring:
                best = min(best, point_to_polyline_mi(y, x, pts))
    return best
