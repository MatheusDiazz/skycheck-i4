"""Geometry behavior: known spherical distances, topology and fail-closed inputs."""

from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.core.geo import (
    EARTH_RADIUS_MI,
    GeometryError,
    geometry_to_polyline_mi,
    haversine_mi,
    point_to_polyline_mi,
    point_to_segment_mi,
)

SQUARE = [[-1, -1], [1, -1], [1, 1], [-1, 1], [-1, -1]]
HOLE = [[-0.5, -0.5], [0.5, -0.5], [0.5, 0.5], [-0.5, 0.5], [-0.5, -0.5]]
EQUATOR_DEGREE_MI = math.pi * EARTH_RADIUS_MI / 180


def test_known_zero_quarter_and_half_circumference() -> None:
    assert haversine_mi((-82, 28), (-82, 28)) == 0
    assert haversine_mi((0, 0), (90, 0)) == pytest.approx(math.pi * EARTH_RADIUS_MI / 2)
    assert haversine_mi((0, 0), (180, 0)) == pytest.approx(math.pi * EARTH_RADIUS_MI)
    assert haversine_mi((0, 0), (0, 1)) == pytest.approx(EQUATOR_DEGREE_MI)


def test_point_distance_uses_finite_arc_interior_and_endpoints() -> None:
    assert point_to_segment_mi((1, 1), (0, 0), (2, 0)) == pytest.approx(EQUATOR_DEGREE_MI)
    assert point_to_segment_mi((3, 1), (0, 0), (2, 0)) == pytest.approx(
        haversine_mi((3, 1), (2, 0))
    )
    assert point_to_segment_mi((-1, 1), (0, 0), (2, 0)) == pytest.approx(
        haversine_mi((-1, 1), (0, 0))
    )


def test_on_arc_endpoint_and_degenerate_corridor_are_supported() -> None:
    assert point_to_segment_mi((1, 0), (0, 0), (2, 0)) == 0
    assert point_to_segment_mi((0, 0), (0, 0), (2, 0)) == 0
    assert point_to_segment_mi((0, 1), (0, 0), (0, 0)) == pytest.approx(EQUATOR_DEGREE_MI)
    assert point_to_polyline_mi((0, 1), [(0, 0), (0, 0)]) == pytest.approx(EQUATOR_DEGREE_MI)


@pytest.mark.parametrize("miles", [19.999, 20.0, 20.001])
def test_distances_around_weather_radius_keep_numeric_boundary(miles: float) -> None:
    latitude = math.degrees(miles / EARTH_RADIUS_MI)
    assert point_to_segment_mi((0, latitude), (-1, 0), (1, 0)) == pytest.approx(miles, abs=1e-9)


def test_polyline_uses_all_segments_and_handles_dateline_for_points() -> None:
    assert point_to_polyline_mi((2, 0.5), [(0, 0), (2, 0), (2, 1)]) == 0
    assert point_to_segment_mi((180, 1), (179, 0), (-179, 0)) == pytest.approx(EQUATOR_DEGREE_MI)
    assert geometry_to_polyline_mi(
        {"type": "Point", "coordinates": [1, 1]}, [(0, 0), (2, 0)]
    ) == pytest.approx(EQUATOR_DEGREE_MI)


@pytest.mark.parametrize(
    "line",
    [
        [(-0.5, 0), (0.5, 0)],  # wholly inside, no boundary crossing
        [(-2, 0), (2, 0)],  # crosses with both endpoints outside
        [(-2, -2), (-1, -1)],  # touches exterior vertex
        [(-1, -1), (1, -1)],  # coincident exterior edge
    ],
)
def test_polygon_containment_crossing_and_touching_are_zero(
    line: list[tuple[float, float]],
) -> None:
    assert geometry_to_polyline_mi({"type": "Polygon", "coordinates": [SQUARE]}, line) == 0


def test_polygon_outside_distance_and_hole_are_measured_to_boundary() -> None:
    assert geometry_to_polyline_mi(
        {"type": "Polygon", "coordinates": [SQUARE]}, [(3, 0), (3, 0)]
    ) == pytest.approx(2 * EQUATOR_DEGREE_MI)
    assert geometry_to_polyline_mi(
        {"type": "Polygon", "coordinates": [SQUARE, HOLE]}, [(-0.1, 0), (0.1, 0)]
    ) == pytest.approx(0.4 * EQUATOR_DEGREE_MI)
    assert (
        geometry_to_polyline_mi(
            {"type": "Polygon", "coordinates": [SQUARE, HOLE]}, [(0.5, -0.5), (0.5, 0.5)]
        )
        == 0
    )  # hole boundary remains a hazard boundary


def test_route_crossing_from_hole_into_filled_polygon_is_zero() -> None:
    assert (
        geometry_to_polyline_mi(
            {"type": "Polygon", "coordinates": [SQUARE, HOLE]}, [(0, 0), (0.8, 0)]
        )
        == 0
    )


def test_polygon_orientation_and_line_order_do_not_change_distance() -> None:
    shape = {"type": "Polygon", "coordinates": [SQUARE, HOLE]}
    reverse = {"type": "Polygon", "coordinates": [SQUARE[::-1], HOLE[::-1]]}
    line = [(-0.1, 0), (0.1, 0)]
    assert geometry_to_polyline_mi(shape, line) == pytest.approx(
        geometry_to_polyline_mi(reverse, line[::-1]), abs=1e-9
    )


def test_antipodal_complement_is_not_inside_small_polygon() -> None:
    distance = geometry_to_polyline_mi(
        {"type": "Polygon", "coordinates": [SQUARE]}, [(179, 0), (179, 0)]
    )
    assert distance > 170 * EQUATOR_DEGREE_MI


def test_multipolygon_uses_union_and_validates_every_component() -> None:
    far = [[5, -1], [7, -1], [7, 1], [5, 1], [5, -1]]
    assert geometry_to_polyline_mi(
        {"type": "MultiPolygon", "coordinates": [[far], [SQUARE]]}, [(3, 0), (3, 0)]
    ) == pytest.approx(2 * EQUATOR_DEGREE_MI)
    with pytest.raises(GeometryError):
        geometry_to_polyline_mi(
            {"type": "MultiPolygon", "coordinates": [[SQUARE], [[[1, 2]]]]},
            [(0, 0), (0.1, 0)],
        )


@pytest.mark.parametrize(
    "coordinate",
    [
        (float("nan"), 0),
        (0, float("inf")),
        (181, 0),
        (0, -91),
        (True, 0),
        ("0", 0),
        (0,),
        (0, 0, 1000),
        None,
    ],
)
def test_invalid_coordinates_raise_instead_of_returning_clear(coordinate: object) -> None:
    with pytest.raises(GeometryError):
        haversine_mi(coordinate, (0, 0))  # type: ignore[arg-type]


@pytest.mark.parametrize("line", [[], [(0, 0)], [(0, 0), (180, 0)], "invalid"])
def test_invalid_or_ambiguous_line_is_rejected(line: object) -> None:
    with pytest.raises(GeometryError):
        point_to_polyline_mi((0, 1), line)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "geometry",
    [
        {},
        {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
        {"type": "Polygon", "coordinates": []},
        {"type": "MultiPolygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [[[-1, -1], [1, -1], [1, 1], [-1, 1]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [2, 0], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 1], [1, 0], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[179, -1], [-179, -1], [-179, 1], [179, -1]]]},
        {"type": "Polygon", "coordinates": [[[0, 81], [1, 81], [1, 82], [0, 81]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [100, 0], [0, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": [SQUARE, SQUARE]},
        {"type": "Polygon", "coordinates": [HOLE, SQUARE]},
        {"type": "Polygon", "coordinates": [SQUARE, HOLE, HOLE]},
        None,
    ],
)
def test_invalid_unsupported_or_ambiguous_geometry_raises(geometry: object) -> None:
    with pytest.raises(GeometryError):
        geometry_to_polyline_mi(geometry, [(0, 0), (0.1, 0)])  # type: ignore[arg-type]


def test_vertex_limits_are_explicit() -> None:
    with pytest.raises(GeometryError, match="1024"):
        point_to_polyline_mi((0, 0), [(0, 0)] * 1025)
    with pytest.raises(GeometryError, match="vertex limit"):
        geometry_to_polyline_mi(
            {"type": "Polygon", "coordinates": [SQUARE] * 205}, [(0, 0), (0.1, 0)]
        )


points = st.tuples(
    st.floats(min_value=-85, max_value=-78, allow_nan=False, allow_infinity=False),
    st.floats(min_value=24, max_value=32, allow_nan=False, allow_infinity=False),
)


def test_point_perpendicular_to_great_circle_has_ninety_degree_distance() -> None:
    assert point_to_segment_mi((0, 90), (0, 0), (2, 0)) == pytest.approx(
        math.pi * EARTH_RADIUS_MI / 2
    )


def test_coordinate_integer_overflow_raises_geometry_error() -> None:
    with pytest.raises(GeometryError):
        haversine_mi((10**400, 0), (0, 0))


def test_concave_polygon_and_overlapping_holes_are_handled_explicitly() -> None:
    concave = [[-1, -1], [1, -1], [1, 1], [0, 0], [-1, 1], [-1, -1]]
    assert (
        geometry_to_polyline_mi(
            {"type": "Polygon", "coordinates": [concave]}, [(-0.1, -0.5), (0.1, -0.5)]
        )
        == 0
    )
    shifted = [[x + 0.25, y] for x, y in HOLE]
    with pytest.raises(GeometryError, match="holes"):
        geometry_to_polyline_mi(
            {"type": "Polygon", "coordinates": [SQUARE, HOLE, shifted]},
            [(0, 0), (0.1, 0)],
        )


def test_resource_limits_apply_before_multipolygon_topology_work() -> None:
    with pytest.raises(GeometryError, match="vertex limit"):
        geometry_to_polyline_mi(
            {"type": "MultiPolygon", "coordinates": [[SQUARE]] * 205},
            [(0, 0), (0.1, 0)],
        )
    with pytest.raises(GeometryError, match="vertex limit"):
        geometry_to_polyline_mi(
            {"type": "MultiPolygon", "coordinates": [[]] * 1025},
            [(0, 0), (0.1, 0)],
        )


@given(a=points, b=points, point=points)
def test_distance_symmetry_endpoint_bound_and_direction_invariance(
    a: tuple[float, float], b: tuple[float, float], point: tuple[float, float]
) -> None:
    assert haversine_mi(a, b) == pytest.approx(haversine_mi(b, a), abs=1e-9)
    distance = point_to_segment_mi(point, a, b)
    assert distance >= 0
    assert distance <= min(haversine_mi(point, a), haversine_mi(point, b)) + 1e-8
    assert distance == pytest.approx(point_to_segment_mi(point, b, a), abs=1e-8)


@given(a=points, b=points, c=points)
def test_spherical_triangle_inequality(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]
) -> None:
    assert haversine_mi(a, c) <= haversine_mi(a, b) + haversine_mi(b, c) + 1e-8
