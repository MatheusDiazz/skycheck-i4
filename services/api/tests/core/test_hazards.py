"""core/hazards.py: thunderstorm distance from CWA areas and METAR TS stations (ADR 0007)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.contracts import StationObs
from skycheck.core.geo import haversine_mi
from skycheck.core.hazards import (
    ThunderstormCheck,
    cwa_expired,
    problem_hits,
    thunderstorm_distance,
)
from skycheck.core.rules import evaluate_segment

AT = datetime(2026, 7, 14, 20, 0, tzinfo=UTC)
# LAL -> TPA, roughly along 28.0 N
LINE = [(-82.019, 27.98764), (-82.53325, 27.97547)]
LOCS = {"KLAL": (-82.019, 27.98764), "KMLB": (-80.64525, 28.10275)}


def square(lon: float, lat: float, half: float = 0.05) -> dict[str, Any]:
    ring = [
        [lon - half, lat - half],
        [lon + half, lat - half],
        [lon + half, lat + half],
        [lon - half, lat + half],
        [lon - half, lat - half],
    ]
    return {"type": "Polygon", "coordinates": [ring]}


def feature(geometry: Any, **props: Any) -> dict[str, Any]:
    return {"type": "Feature", "geometry": geometry, "properties": props}


def obs(icao: str, *wx: str, missing: bool = False) -> StationObs:
    return StationObs(
        icao=icao,
        missing=missing,
        observed_at=None if missing else AT,
        visibility_mi=None if missing else 10,
        sky_reported=not missing,
        present_weather=list(wx),
        raw_ref=None if missing else f"metar:{icao}:x",
    )


def check(cwa: Any = (), stations: Any = (), line: Any = LINE) -> ThunderstormCheck:
    return thunderstorm_distance(
        line,
        cwa_features=None if cwa is None else list(cwa),
        stations=list(stations),
        station_locations=LOCS,
        at=AT,
    )


def test_no_cwa_and_no_ts_is_a_complete_empty_check() -> None:
    res = check(stations=[obs("KLAL", "-RA")])
    assert res == ThunderstormCheck(True, None, None)
    assert problem_hits(res) == []


def test_failed_cwa_feed_is_unchecked() -> None:
    res = check(cwa=None)
    assert not res.checked and res.distance_mi is None
    assert [h.rule_id for h in problem_hits(res)] == ["NO_DATA"]
    assert all(h.color == "red" for h in problem_hits(res))


def test_unknown_segment_line_is_unchecked() -> None:
    res = check(line=None)
    assert not res.checked
    assert "segment geometry is unknown" in problem_hits(res)[0].message


def test_cwa_polygon_crossing_the_segment_is_distance_zero() -> None:
    res = check(cwa=[("cwa:a", feature(square(-82.3, 27.98)))])
    assert res.checked and res.distance_mi == 0 and res.nearest == "cwa:a"


def test_cwa_polygon_far_away_is_measured_not_dropped() -> None:
    res = check(cwa=[("cwa:far", feature(square(-80.6, 28.1)))])
    assert res.checked and res.distance_mi is not None and res.distance_mi > 60


def test_nearest_of_several_wins() -> None:
    res = check(
        cwa=[("cwa:far", feature(square(-80.6, 28.1))), ("cwa:near", feature(square(-82.3, 28.3)))]
    )
    assert res.nearest == "cwa:near" and res.distance_mi is not None and res.distance_mi < 25


def test_cwa_hazard_property_never_drops_a_feature() -> None:
    res = check(cwa=[("cwa:x", feature(square(-82.3, 27.98), hazard="IFR"))])
    assert res.distance_mi == 0


@pytest.mark.parametrize(
    ("props", "expired"),
    [
        ({"validTimeTo": "2026-07-14T19:59:00Z"}, True),
        ({"validTimeTo": "2026-07-14T20:00:00Z"}, False),
        ({"validTimeTo": "2026-07-14T21:00:00+00:00"}, False),
        ({"validTimeTo": "garbage"}, False),
        ({"validTimeTo": "2026-07-14T19:00:00"}, False),  # naive: unknown, kept
        ({}, False),
        ({"expireTime": "2026-07-14T10:00:00Z"}, True),
    ],
)
def test_cwa_expiry_drops_only_clearly_expired(props: dict[str, Any], expired: bool) -> None:
    assert cwa_expired(props, at=AT) is expired
    res = check(cwa=[("cwa:t", feature(square(-82.3, 27.98), **props))])
    assert res.checked
    assert res.distance_mi == (None if expired else 0)


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        {"type": "Feature", "properties": {}},
        feature({"type": "LineString", "coordinates": [[0, 0], [1, 1]]}),
        feature({"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]}),
        feature(None),
    ],
)
def test_unmeasurable_cwa_is_unchecked(bad: Any) -> None:
    res = check(cwa=[("cwa:bad", bad)])
    assert not res.checked
    assert any("cwa:bad" in h.message for h in problem_hits(res))


def test_measured_storm_is_kept_next_to_a_bad_cwa() -> None:
    res = check(cwa=[("cwa:bad", "x"), ("cwa:ok", feature(square(-82.3, 27.98)))])
    assert not res.checked and res.distance_mi == 0 and res.nearest == "cwa:ok"


@pytest.mark.parametrize("wx", ["TS", "+TSRA", "VCTS", "-TSRA"])
def test_metar_ts_station_is_measured(wx: str) -> None:
    res = check(stations=[obs("KMLB", wx)])
    expected = haversine_mi(LOCS["KMLB"], LINE[0])
    assert res.checked and res.nearest == "metar:KMLB:x"
    assert res.distance_mi == pytest.approx(expected, abs=0.01)


def test_missing_station_carries_no_ts_evidence() -> None:
    assert check(stations=[obs("KLAL", missing=True)]) == ThunderstormCheck(True, None, None)


def test_ts_station_without_location_is_unchecked() -> None:
    res = check(stations=[obs("KXYZ", "TS")])
    assert not res.checked and "KXYZ" in problem_hits(res)[0].message


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError):
        thunderstorm_distance(
            LINE, cwa_features=[], stations=[], station_locations={}, at=AT.replace(tzinfo=None)
        )


# ---------------------------------------------------------------- with the rules


def _status(res: ThunderstormCheck) -> Any:
    from skycheck.contracts import SegmentInfo

    return evaluate_segment(
        SegmentInfo(segment_id="LAL-TPA", stations=["KLAL"]),
        [obs("KLAL")],
        valid_at=AT,
        traffic_color="green",
        p_below_limits=0.0,
        hazards_checked=res.checked or res.distance_mi is not None,
        thunderstorm_distance_mi=res.distance_mi,
        freshness_hits=problem_hits(res),
    )


def test_storm_within_20_is_red_ts_within_20() -> None:
    st_ = _status(check(cwa=[("cwa:a", feature(square(-82.3, 28.2)))]))
    assert st_.color == "red" and any(h.rule_id == "TS_WITHIN_20" for h in st_.hits)


def test_storm_beyond_20_is_not_a_hit() -> None:
    st_ = _status(check(cwa=[("cwa:far", feature(square(-80.6, 28.1)))]))
    assert st_.color == "green" and st_.hits == []


def test_incomplete_check_with_known_storm_shows_both_reasons() -> None:
    st_ = _status(check(cwa=[("cwa:bad", "x"), ("cwa:ok", feature(square(-82.3, 27.98)))]))
    ids = {h.rule_id for h in st_.hits}
    assert st_.color == "red" and {"TS_WITHIN_20", "NO_DATA"} <= ids


def test_failed_cwa_is_red_never_green() -> None:
    st_ = _status(check(cwa=None))
    assert st_.color == "red" and all(h.rule_id == "NO_DATA" for h in st_.hits)


lon = st.floats(min_value=-83.5, max_value=-80.0)
lat = st.floats(min_value=27.0, max_value=29.5)


@given(
    lon,
    lat,
    st.lists(st.tuples(lon, lat), max_size=3),
    st.booleans(),
)
def test_adding_evidence_never_makes_the_status_greener(
    x: float, y: float, extra: list[tuple[float, float]], add_bad: bool
) -> None:
    """Rule 3 for hazards: more CWA areas (or a bad one) can only keep or raise severity."""
    order = {"green": 0, "yellow": 1, "red": 2}
    base = [("cwa:0", feature(square(x, y)))]
    more = base + [(f"cwa:{i + 1}", feature(square(a, b))) for i, (a, b) in enumerate(extra)]
    if add_bad:
        more.append(("cwa:bad", "x"))
    before = _status(check(cwa=base)).color
    after = _status(check(cwa=more)).color
    assert order[after] >= order[before]


def test_expired_cwa_window_is_relative_to_at() -> None:
    props = {"validTimeTo": (AT - timedelta(seconds=1)).isoformat()}
    assert cwa_expired(props, at=AT)
    assert not cwa_expired(props, at=AT - timedelta(seconds=2))


def test_latest_end_time_wins_on_conflicting_keys() -> None:
    props = {"validTimeTo": "2026-07-14T19:00:00Z", "expireTime": "2026-07-14T21:00:00Z"}
    assert not cwa_expired(props, at=AT)
