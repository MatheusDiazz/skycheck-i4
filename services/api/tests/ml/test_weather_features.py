"""Weather-model features: no leakage past the issue time, adapters, missing -> NaN."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from skycheck.ml.weather_features import (
    CEIL_NONE_FT,
    WxObs,
    build_features,
    feature_names,
    group_by_station,
    obs_from_awc_json,
    obs_from_metar_text,
)

STATIONS = ["KLAL", "KTPA", "KMCO"]
COORDS = {"KLAL": (27.99, -82.02), "KTPA": (27.96, -82.54), "KMCO": (28.43, -81.31)}
T = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)


def _obs(
    station: str,
    t: datetime,
    *,
    vis: float | None = 10.0,
    wx: tuple[str, ...] = (),
    ceil: float | None = None,
    sky: bool = True,
) -> WxObs:
    return WxObs(
        station=station,
        observed_at=t,
        visibility_mi=vis,
        sky_reported=sky,
        ceiling_ft=ceil,
        weather=wx,
        temp_c=32.0,
        dewpoint_c=24.0,
        wind_dir_deg=180.0,
        wind_speed_kt=8.0,
        altimeter_inhg=30.05,
    )


def _history() -> list[WxObs]:
    out = []
    for s in STATIONS:
        for k in range(0, 8 * 60, 20):
            out.append(_obs(s, T - timedelta(minutes=k + 7), vis=10.0 - (k % 3)))
    out.append(_obs("KTPA", T - timedelta(minutes=30), vis=2.0, wx=("+TSRA",), ceil=800.0))
    return out


def _feat(history: list[WxObs], station: str = "KLAL", lead: float = 1.0) -> list[float]:
    return build_features(
        group_by_station(history), station, T, lead, stations=STATIONS, coords=COORDS
    )


def _same(a: list[float], b: list[float]) -> bool:
    return all((math.isnan(x) and math.isnan(y)) or x == y for x, y in zip(a, b, strict=True))


def test_feature_vector_matches_names() -> None:
    f = _feat(_history())
    assert len(f) == len(feature_names(STATIONS))


def test_neighbor_storm_is_seen() -> None:
    names = feature_names(STATIONS)
    f = dict(zip(names, _feat(_history()), strict=True))
    assert f["nbr_ts_any_1h"] == 1.0
    assert f["nbr_vis_min_1h"] == 2.0
    assert f["ts_1h"] == 0.0
    assert f["st_KLAL"] == 1.0 and f["st_KTPA"] == 0.0


@settings(max_examples=40, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(STATIONS),
            st.integers(min_value=0, max_value=6 * 60),
            st.one_of(st.none(), st.floats(min_value=0, max_value=10)),
            st.sampled_from([(), ("+TSRA",), ("VCTS",), ("BR",)]),
            st.one_of(st.none(), st.floats(min_value=100, max_value=12000)),
        ),
        max_size=30,
    )
)
def test_no_leakage_from_future_observations(future: list[tuple]) -> None:  # type: ignore[type-arg]
    """Adding ANY observations after t (any station) leaves every feature at t unchanged."""
    base = _history()
    extra = [
        _obs(s, T + timedelta(minutes=m + 1), vis=v, wx=wx, ceil=c) for s, m, v, wx, c in future
    ]
    assert _same(_feat(base), _feat(base + extra))


def test_no_leakage_when_future_obs_are_changed() -> None:
    """Rewriting the obs after t (e.g. a storm arrives) does not change features at t."""
    calm_after = _history() + [_obs("KLAL", T + timedelta(minutes=30))]
    storm_after = _history() + [
        _obs("KLAL", T + timedelta(minutes=30), vis=0.5, wx=("+TSRA",), ceil=300.0)
    ]
    for lead in (0, 1, 2, 3):
        assert _same(_feat(calm_after, lead=lead), _feat(storm_after, lead=lead))


def test_order_of_history_does_not_matter() -> None:
    h = _history()
    assert _same(_feat(h), _feat(list(reversed(h))))


def test_missing_inputs_are_nan_and_clear_sky_is_not() -> None:
    names = feature_names(STATIONS)
    hist = [_obs("KLAL", T - timedelta(minutes=10), vis=None, sky=False)]
    f = dict(zip(names, _feat(hist), strict=True))
    assert math.isnan(f["vis_now"]) and math.isnan(f["ceil_now"])
    hist = [_obs("KLAL", T - timedelta(minutes=10), ceil=None, sky=True)]
    f = dict(zip(names, _feat(hist), strict=True))
    assert f["ceil_now"] == CEIL_NONE_FT
    f = dict(zip(names, _feat([]), strict=True))
    assert math.isnan(f["obs_age_min"]) and math.isnan(f["vis_now"])


def test_naive_issue_time_rejected() -> None:
    with pytest.raises(ValueError):
        build_features({}, "KLAL", T.replace(tzinfo=None), 0, stations=STATIONS, coords=COORDS)


def test_metar_text_adapter() -> None:
    o = obs_from_metar_text(
        "KLAL 181830Z 27035G49KT 2SM +TSRA OVC050 31/24 A3003", T, station="KLAL"
    )
    assert o.observed_at == datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    assert o.visibility_mi == 2.0 and o.ceiling_ft == 5000.0 and o.ts and o.sky_reported
    assert o.wind_gust_kt == 49.0 and o.altimeter_inhg == 30.03
    missing = obs_from_metar_text("KBOW 181835Z AUTO 13017KT TS 26/25 A2997", T)
    assert missing.visibility_mi is None and not missing.sky_reported


def test_awc_json_adapter() -> None:
    rec = {
        "icaoId": "KLAL",
        "obsTime": int(T.timestamp()),
        "temp": 31,
        "dewp": 24,
        "wdir": "VRB",
        "wspd": 5,
        "wgst": None,
        "visib": "10+",
        "altim": 1016.9,
        "wxString": "VCTS",
        "clouds": [{"cover": "BKN", "base": 2500, "type": "CB"}],
        "rawOb": "KLAL 181800Z VRB05KT 10SM VCTS BKN025CB 31/24 A3003",
    }
    o = obs_from_awc_json(rec)
    assert o.station == "KLAL" and o.observed_at == T
    assert o.visibility_mi == 10.0 and o.ceiling_ft == 2500.0 and o.sky_reported
    assert o.vcts and not o.ts and o.cb_tcu and o.wind_dir_deg is None
    assert o.altimeter_inhg == pytest.approx(30.03, abs=0.01)
    no_base = obs_from_awc_json(rec | {"clouds": [{"cover": "OVC", "base": None}]})
    assert not no_base.sky_reported and no_base.ceiling_ft is None
    no_sky = obs_from_awc_json(rec | {"clouds": []})
    assert not no_sky.sky_reported
    with pytest.raises(ValueError):
        obs_from_awc_json({"visib": 10})


def test_replace_keeps_frozen_semantics() -> None:
    o = _obs("KLAL", T)
    assert replace(o, visibility_mi=1.0).visibility_mi == 1.0 and o.visibility_mi == 10.0
