import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.core import geo
from tests.core.conftest import LINE, square


def test_haversine_known_distance() -> None:
    # KTPA -> KMCO: equirectangular check gives ~80.5 statute miles
    d = geo.haversine_mi(27.97547, -82.53325, 28.42889, -81.31603)
    dy = 0.45342 * 69.093
    dx = 1.21722 * 69.093 * math.cos(math.radians(28.2))
    assert d == pytest.approx(math.hypot(dx, dy), rel=0.002)
    assert geo.haversine_mi(28, -82, 28, -82) == 0


def test_one_degree_latitude() -> None:
    assert geo.haversine_mi(27, -82, 28, -82) == pytest.approx(69.09, abs=0.1)


@given(
    st.floats(25, 31),
    st.floats(-87, -80),
    st.floats(0, 360),
    st.floats(0, 100),
)
def test_destination_point_round_trip(lat: float, lon: float, brg: float, d: float) -> None:
    lat2, lon2 = geo.destination_point(lat, lon, brg, d)
    assert geo.haversine_mi(lat, lon, lat2, lon2) == pytest.approx(d, abs=1e-6)


def test_point_to_polyline_perpendicular_and_endpoints() -> None:
    mid_lon = (LINE[0][0] + LINE[1][0]) / 2
    mid_lat = (LINE[0][1] + LINE[1][1]) / 2
    lat, lon = geo.destination_point(mid_lat, mid_lon, 0, 15)
    assert geo.point_to_polyline_mi(lat, lon, LINE) == pytest.approx(15, abs=0.1)
    # beyond the TPA end: distance is to the endpoint
    lat, lon = geo.destination_point(LINE[0][1], LINE[0][0], 270, 7)
    assert geo.point_to_polyline_mi(lat, lon, LINE) == pytest.approx(7, abs=0.01)
    # on the line
    assert geo.point_to_polyline_mi(LINE[1][1], LINE[1][0], LINE) == pytest.approx(0, abs=1e-6)


def test_point_to_polyline_single_point_and_errors() -> None:
    assert geo.point_to_polyline_mi(27, -82, [(-82, 28)]) == pytest.approx(69.09, abs=0.1)
    with pytest.raises(ValueError):
        geo.point_to_polyline_mi(27, -82, [])
    with pytest.raises(ValueError):
        geo.point_to_polyline_mi(27, -82, [(math.nan, 28)])


def test_polygon_containing_or_crossing_is_zero() -> None:
    # line vertex inside
    assert geo.polygon_distance_mi(square(27.98764, -82.019), LINE) == 0
    # polygon straddles the middle of the line, no vertex inside
    assert geo.polygon_distance_mi(square(27.98, -82.27), LINE) == 0
    # whole line inside a huge polygon
    assert geo.polygon_distance_mi(square(28, -82.3, 2), LINE) == 0


def test_polygon_distance_far() -> None:
    lat, lon = geo.destination_point(27.98, -82.27, 0, 30)
    d = geo.polygon_distance_mi(square(lat, lon, 0.01), LINE)
    assert 28 < d < 30


def test_polygon_hole_and_multipolygon() -> None:
    outer = [[-83.0, 27.0], [-81.0, 27.0], [-81.0, 29.0], [-83.0, 29.0], [-83.0, 27.0]]
    hole = [[-82.9, 27.5], [-81.5, 27.5], [-81.5, 28.5], [-82.9, 28.5], [-82.9, 27.5]]
    poly = {"type": "Polygon", "coordinates": [outer, hole]}
    d = geo.polygon_distance_mi(poly, LINE)  # line lies inside the hole
    assert d > 20
    multi = {
        "type": "MultiPolygon",
        "coordinates": [square(30, -85)["coordinates"], square(27.98, -82.27)["coordinates"]],
    }
    assert geo.polygon_distance_mi(multi, LINE) == 0


def test_polygon_touching_vertex_is_zero() -> None:
    ring = [[-82.019, 27.98764], [-81.9, 28.1], [-81.8, 28.0], [-82.019, 27.98764]]
    assert geo.polygon_distance_mi({"type": "Polygon", "coordinates": [ring]}, LINE) == 0


def test_bad_geometry_raises() -> None:
    with pytest.raises(ValueError):
        geo.polygon_distance_mi({"type": "Point", "coordinates": [0, 0]}, LINE)
    with pytest.raises(ValueError):
        geo.polygon_distance_mi({"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]}, LINE)
    with pytest.raises(ValueError):
        geo.polygon_distance_mi({"type": "MultiPolygon", "coordinates": []}, LINE)
