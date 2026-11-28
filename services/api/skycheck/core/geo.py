"""Pure horizontal geometry for the I-4 weather rules.

Coordinates are two-dimensional GeoJSON ``(longitude, latitude)`` degrees.
Distances use a mean-radius sphere and minor great-circle arcs, not an ellipsoid.
Polygon edges use that same spherical model; this differs from RFC 7946's linear
longitude/latitude interpolation. The caller must not claim survey accuracy.

Point/line distances support the globe except ambiguous antipodal arcs. Polygon
operations deliberately support small, nonpolar, non-antimeridian polygons only:
each ring spans less than 90 degrees in either axis and lies in one hemisphere.
Malformed, unsupported, self-intersecting or ambiguous geometry raises
``GeometryError``. Feed adapters must convert that failure to NO_DATA, not omit it.
No weather threshold, status, clock, network or LLM is used in this module.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

Coordinate = tuple[float, float]
Vector = tuple[float, float, float]
# Physical model / unit conversion, not a weather cutoff. Mean Earth radius in
# meters and the exact number of meters in one international statute mile.
EARTH_RADIUS_MI = 6_371_008.8 / 1_609.344
_ANGLE_EPS = 1e-10  # numerical boundary tolerance, about 0.64 mm on this sphere
_AREA_EPS = 1e-14  # numerically ambiguous tiny spherical ring area, steradians
_MAX_VERTICES = 1024  # bound quadratic topology validation of untrusted polygons


class GeometryError(ValueError):
    """Geometry cannot be evaluated safely under the supported spherical model."""


def _array(value: object, label: str) -> Sequence[object]:
    if not isinstance(value, (list, tuple)):
        raise GeometryError(f"{label} must be an array")
    return value


def _coordinate(value: object) -> Coordinate:
    parts = _array(value, "coordinate")
    if len(parts) != 2:
        raise GeometryError("coordinate must contain longitude and latitude only")
    x, y = parts
    if (
        isinstance(x, bool)
        or isinstance(y, bool)
        or not isinstance(x, (int, float))
        or not isinstance(y, (int, float))
    ):
        raise GeometryError("coordinate values must be finite numbers")
    try:
        lon, lat = float(x), float(y)
    except OverflowError:
        raise GeometryError("coordinate values must be finite numbers") from None
    if not math.isfinite(lon) or not math.isfinite(lat):
        raise GeometryError("coordinate values must be finite numbers")
    if not -180 <= lon <= 180 or not -90 <= lat <= 90:
        raise GeometryError("coordinate is outside longitude/latitude bounds")
    return lon, lat


def _vector(coordinate: Coordinate) -> Vector:
    lon, lat = map(math.radians, coordinate)
    return math.cos(lat) * math.cos(lon), math.cos(lat) * math.sin(lon), math.sin(lat)


def _dot(a: Vector, b: Vector) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vector, b: Vector) -> Vector:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(a: Vector) -> float:
    return math.sqrt(_dot(a, a))


def _unit(a: Vector) -> Vector:
    length = _norm(a)
    if length <= _ANGLE_EPS:
        raise GeometryError("geometry has an ambiguous direction")
    return a[0] / length, a[1] / length, a[2] / length


def _angle(a: Vector, b: Vector) -> float:
    return math.atan2(_norm(_cross(a, b)), max(-1.0, min(1.0, _dot(a, b))))


def _arc(a: Vector, b: Vector) -> float:
    angle = _angle(a, b)
    if math.pi - angle <= _ANGLE_EPS:
        raise GeometryError("antipodal endpoints do not define a unique minor arc")
    return angle


def _on_arc(point: Vector, a: Vector, b: Vector) -> bool:
    length = _arc(a, b)
    if length <= _ANGLE_EPS:
        return _angle(point, a) <= _ANGLE_EPS
    normal = _unit(_cross(a, b))
    return abs(_dot(point, normal)) <= _ANGLE_EPS and (
        _angle(a, point) + _angle(point, b) <= length + _ANGLE_EPS
    )


def _point_arc_angle(point: Vector, a: Vector, b: Vector) -> float:
    length = _arc(a, b)
    best = min(_angle(point, a), _angle(point, b))
    if length <= _ANGLE_EPS:
        return best
    normal = _unit(_cross(a, b))
    amount = _dot(point, normal)
    projection = (
        point[0] - amount * normal[0],
        point[1] - amount * normal[1],
        point[2] - amount * normal[2],
    )
    if _norm(projection) <= _ANGLE_EPS:
        return best
    candidate = _unit(projection)
    for projected in (candidate, (-candidate[0], -candidate[1], -candidate[2])):
        if _on_arc(projected, a, b):
            best = min(best, _angle(point, projected))
    return 0.0 if best <= _ANGLE_EPS else best


def _arcs_intersect(a: Vector, b: Vector, c: Vector, d: Vector) -> bool:
    ab, cd = _arc(a, b), _arc(c, d)
    if ab <= _ANGLE_EPS:
        return _on_arc(a, c, d)
    if cd <= _ANGLE_EPS:
        return _on_arc(c, a, b)
    crossing = _cross(_unit(_cross(a, b)), _unit(_cross(c, d)))
    if _norm(crossing) <= _ANGLE_EPS:
        return any(_on_arc(p, a, b) for p in (c, d)) or any(_on_arc(p, c, d) for p in (a, b))
    point = _unit(crossing)
    return any(
        _on_arc(p, a, b) and _on_arc(p, c, d) for p in (point, (-point[0], -point[1], -point[2]))
    )


def _arcs_angle(a: Vector, b: Vector, c: Vector, d: Vector) -> float:
    if _arcs_intersect(a, b, c, d):
        return 0.0
    return min(
        _point_arc_angle(a, c, d),
        _point_arc_angle(b, c, d),
        _point_arc_angle(c, a, b),
        _point_arc_angle(d, a, b),
    )


def _line(line: Sequence[Coordinate]) -> tuple[Vector, ...]:
    raw = _array(line, "polyline")
    if not 2 <= len(raw) <= _MAX_VERTICES:
        raise GeometryError("polyline requires between 2 and 1024 positions")
    points = tuple(_vector(_coordinate(coordinate)) for coordinate in raw)
    for a, b in zip(points, points[1:], strict=False):
        _arc(a, b)
    return points


def haversine_mi(a: Coordinate, b: Coordinate) -> float:
    """Great-circle distance in statute miles, stable at zero and antipodal points."""
    # The vector atan2 form gives the same spherical central angle as haversine
    # without losing precision near coincident or opposite points.
    return EARTH_RADIUS_MI * _angle(_vector(_coordinate(a)), _vector(_coordinate(b)))


def point_to_segment_mi(point: Coordinate, start: Coordinate, end: Coordinate) -> float:
    """Minimum distance to the finite minor arc, including its endpoints."""
    return EARTH_RADIUS_MI * _point_arc_angle(
        _vector(_coordinate(point)), _vector(_coordinate(start)), _vector(_coordinate(end))
    )


def point_to_polyline_mi(point: Coordinate, line: Sequence[Coordinate]) -> float:
    """Minimum point distance across all finite arcs in the corridor polyline."""
    p, vertices = _vector(_coordinate(point)), _line(line)
    return EARTH_RADIUS_MI * min(
        _point_arc_angle(p, a, b) for a, b in zip(vertices, vertices[1:], strict=False)
    )


@dataclass(frozen=True)
class _Ring:
    vertices: tuple[Vector, ...]
    center: Vector

    @property
    def edges(self) -> tuple[tuple[Vector, Vector], ...]:
        return tuple(zip(self.vertices, self.vertices[1:], strict=False))


def _location(point: Vector, ring: _Ring) -> int:
    """Return 0 on a boundary, 1 inside, -1 outside this small spherical ring."""
    if any(_point_arc_angle(point, a, b) <= _ANGLE_EPS for a, b in ring.edges):
        return 0
    # Spherical winding also winds around the antipodal complement. Small rings
    # here have one supported hemisphere, so that complement is explicitly out.
    if _dot(point, ring.center) <= 0:
        return -1
    winding = math.fsum(
        math.atan2(_dot(point, _cross(a, b)), _dot(a, b) - _dot(point, a) * _dot(point, b))
        for a, b in ring.edges
    )
    return 1 if abs(winding) > math.pi else -1


def _ring(value: object) -> _Ring:
    raw = _array(value, "polygon ring")
    if not 4 <= len(raw) <= _MAX_VERTICES:
        raise GeometryError("ring requires between 4 and 1024 positions")
    coordinates = tuple(_coordinate(c) for c in raw)
    if coordinates[0] != coordinates[-1] or len(set(coordinates[:-1])) != len(raw) - 1:
        raise GeometryError("ring must be closed without repeated interior vertices")
    lons, lats = zip(*coordinates, strict=True)
    if max(lons) - min(lons) >= 90 or max(lats) - min(lats) >= 90 or max(map(abs, lats)) >= 80:
        raise GeometryError("large, polar or antimeridian rings are unsupported")
    vertices = tuple(_vector(c) for c in coordinates)
    center = _unit(
        (
            math.fsum(v[0] for v in vertices[:-1]),
            math.fsum(v[1] for v in vertices[:-1]),
            math.fsum(v[2] for v in vertices[:-1]),
        )
    )
    if any(_dot(center, v) <= _ANGLE_EPS for v in vertices):
        raise GeometryError("ring must lie within one hemisphere")
    ring = _Ring(vertices, center)
    for index, (a, b) in enumerate(ring.edges):
        if _arc(a, b) <= _ANGLE_EPS:
            raise GeometryError("ring has a zero-length edge")
        for other_index, (c, d) in enumerate(ring.edges):
            if other_index <= index + 1 or (index == 0 and other_index == len(ring.edges) - 1):
                continue
            if _arcs_intersect(a, b, c, d):
                raise GeometryError("ring self-intersects")
    # Triangulate a small simple ring about its first vertex. Signed spherical
    # excess is orientation-independent after taking the absolute total.
    anchor = vertices[0]
    area = math.fsum(
        2
        * math.atan2(_dot(anchor, _cross(a, b)), 1 + _dot(anchor, a) + _dot(a, b) + _dot(b, anchor))
        for a, b in zip(vertices[1:-2], vertices[2:-1], strict=True)
    )
    if abs(area) <= _AREA_EPS:
        raise GeometryError("ring area is degenerate or numerically ambiguous")
    return ring


def _rings_intersect(a: _Ring, b: _Ring) -> bool:
    return any(_arcs_intersect(p, q, r, s) for p, q in a.edges for r, s in b.edges)


def _polygon(value: object) -> tuple[_Ring, ...]:
    raw = _array(value, "polygon coordinates")
    if not raw or len(raw) > _MAX_VERTICES:
        raise GeometryError("polygon is empty or exceeds the vertex limit")
    count = 0
    for ring in raw:
        count += len(_array(ring, "polygon ring"))
        if count > _MAX_VERTICES:
            raise GeometryError("polygon exceeds the vertex limit")
    rings = tuple(_ring(r) for r in raw)
    exterior = rings[0]
    for index, hole in enumerate(rings[1:], start=1):
        if _rings_intersect(exterior, hole) or _location(hole.vertices[0], exterior) != 1:
            raise GeometryError("hole must lie strictly inside the exterior")
        for other in rings[1:index]:
            if (
                _rings_intersect(hole, other)
                or _location(hole.vertices[0], other) >= 0
                or (_location(other.vertices[0], hole) >= 0)
            ):
                raise GeometryError("polygon holes intersect or overlap")
    return rings


def _polygon_line_angle(rings: tuple[_Ring, ...], line: tuple[Vector, ...]) -> float:
    for point in line:
        outside = _location(point, rings[0])
        holes = [_location(point, hole) for hole in rings[1:]]
        if outside == 0 or 0 in holes or (outside == 1 and all(h == -1 for h in holes)):
            return 0.0
    return min(
        _arcs_angle(a, b, c, d)
        for ring in rings
        for a, b in ring.edges
        for c, d in zip(line, line[1:], strict=False)
    )


def geometry_to_polyline_mi(geometry: Mapping[str, object], line: Sequence[Coordinate]) -> float:
    """Distance from a Point/Polygon/MultiPolygon hazard to the corridor.

    All components are validated before distance calculation; an invalid second
    polygon cannot be concealed by an intersecting first polygon. MultiPolygon
    is evaluated as a union. Unsupported/empty geometry is never a clear result.
    """
    if not isinstance(geometry, Mapping):
        raise GeometryError("geometry must be an object")
    vertices = _line(line)
    kind, coordinates = geometry.get("type"), geometry.get("coordinates")
    if kind == "Point":
        point = _vector(_coordinate(coordinates))
        return EARTH_RADIUS_MI * min(
            _point_arc_angle(point, a, b) for a, b in zip(vertices, vertices[1:], strict=False)
        )
    polygons: tuple[tuple[_Ring, ...], ...]
    if kind == "Polygon":
        polygons = (_polygon(coordinates),)
    elif kind == "MultiPolygon":
        raw = _array(coordinates, "multipolygon coordinates")
        if not raw:
            raise GeometryError("multipolygon must not be empty")
        if len(raw) > _MAX_VERTICES:
            raise GeometryError("multipolygon exceeds the vertex limit")
        count = 0
        for polygon in raw:
            for ring in _array(polygon, "polygon coordinates"):
                count += len(_array(ring, "polygon ring"))
                if count > _MAX_VERTICES:
                    raise GeometryError("multipolygon exceeds the vertex limit")
        polygons = tuple(_polygon(polygon) for polygon in raw)
    else:
        raise GeometryError("unsupported hazard geometry type")
    return EARTH_RADIUS_MI * min(_polygon_line_angle(polygon, vertices) for polygon in polygons)
