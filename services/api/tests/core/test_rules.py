from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from skycheck.contracts import SEVERITY, Color, RuleHit
from skycheck.core import fact_ids, geo, rules
from skycheck.core.rules import combine, evaluate_segment, weather_hits
from skycheck.core.thresholds import TS_RADIUS, VIS_MIN
from tests.core.conftest import COORDS, LINE, T0, hazard, inputs, obs, square

MID_LAT = (LINE[0][1] + LINE[1][1]) / 2
MID_LON = (LINE[0][0] + LINE[1][0]) / 2


def _with_klal(**kw: Any) -> rules.SegmentInputs:
    return inputs(obs_by_icao={"KLAL": obs("KLAL", **kw), "KTPA": obs("KTPA")})


def _ids(status: Any) -> set[str]:
    return {h.rule_id for h in status.hits}


# ------------------------------------------------------------------ color table
@pytest.mark.parametrize(
    ("kw", "rule_id", "color"),
    [
        # visibility
        ({"vis": 2.99}, "VIS_LT_3", "red"),
        ({"vis": 3}, "VIS_3_5", "yellow"),
        ({"vis": 4}, "VIS_3_5", "yellow"),
        ({"vis": 5}, "VIS_3_5", "yellow"),
        ({"vis": 5.01}, None, "green"),
        ({"vis": 0}, "VIS_LT_3", "red"),
        # ceiling
        ({"ceil": 999}, "CEIL_LT_1000", "red"),
        ({"ceil": 1000}, "CEIL_1000_3000", "yellow"),
        ({"ceil": 3000}, "CEIL_1000_3000", "yellow"),
        ({"ceil": 3001}, None, "green"),
        ({"ceil": None}, None, "green"),  # CLR
        # thunderstorm at the station
        ({"wx": ["TS"]}, "TS_WITHIN_20", "red"),
        ({"wx": ["+TSRA"]}, "TS_WITHIN_20", "red"),
        ({"wx": ["-TSRA"]}, "TS_WITHIN_20", "red"),
        ({"wx": ["VCTS"]}, "TS_WITHIN_20", "red"),
        ({"wx": ["RA", "BR"]}, None, "green"),
    ],
)
def test_station_color_table(kw: dict[str, Any], rule_id: str | None, color: Color) -> None:
    s = evaluate_segment(_with_klal(**kw))
    assert s.color == color
    assert s.weather_color == color
    assert s.traffic_color == "green"
    if rule_id is None:
        assert s.hits == []
    else:
        assert [h.rule_id for h in s.hits] == [rule_id]
        assert s.hits[0].fact_ids == [fact_ids.metar("KLAL", T0 - timedelta(minutes=10))]


@pytest.mark.parametrize(
    ("p", "rule_id", "color"),
    [
        (0.0, None, "green"),
        (0.30, None, "green"),
        (0.31, "P_BELOW_GT_30", "yellow"),
        (0.60, "P_BELOW_GT_30", "yellow"),
        (0.61, "P_BELOW_GT_60", "red"),
        (1.0, "P_BELOW_GT_60", "red"),
        (None, "NO_PREDICTION", "yellow"),
    ],
)
def test_prediction_table(p: float | None, rule_id: str | None, color: Color) -> None:
    s = evaluate_segment(inputs(p_below_limits=p, prediction_cause="thunderstorm"))
    assert s.color == color
    assert [h.rule_id for h in s.hits] == ([rule_id] if rule_id else [])
    if rule_id:
        assert s.hits[0].fact_ids == [fact_ids.prediction("LAL-TPA", T0)]


def test_no_prediction_is_never_green() -> None:
    s = evaluate_segment(inputs(p_below_limits=None))
    assert s.color == "yellow"
    assert s.hits[0].message.startswith("no forecast available")


def test_bad_prediction_fails_red() -> None:
    for p in (float("nan"), -0.1, 1.5):
        s = evaluate_segment(inputs(p_below_limits=p))
        assert s.color == "red"
        assert "NO_DATA" in _ids(s)


def test_worst_station_wins_and_messages() -> None:
    m = {"KLAL": obs("KLAL", vis=2, ceil=800), "KTPA": obs("KTPA", vis=4)}
    s = evaluate_segment(inputs(obs_by_icao=m))
    assert s.color == "red"
    msgs = {h.message for h in s.hits}
    assert "visibility 2 mi at KLAL, minimum 3 mi" in msgs
    assert "ceiling 800 ft at KLAL, minimum 1,000 ft" in msgs
    assert any(h.rule_id == "VIS_3_5" and "KTPA" in h.message for h in s.hits)
    vis_hit = next(h for h in s.hits if h.rule_id == "VIS_LT_3")
    assert vis_hit.threshold == VIS_MIN.value
    assert vis_hit.threshold_source == VIS_MIN.source


def test_ts_message() -> None:
    s = evaluate_segment(_with_klal(wx=["+TSRA"]))
    assert s.hits[0].message == "thunderstorm at KLAL (+TSRA)"
    assert s.hits[0].threshold_source == TS_RADIUS.source


# ------------------------------------------------------------------ neighbour TS
def _neighbour(dist_mi: float, wx: str = "TSRA", **kw: Any) -> rules.SegmentInputs:
    lat, lon = geo.destination_point(MID_LAT, MID_LON, 0, dist_mi)
    m = {"KLAL": obs("KLAL"), "KTPA": obs("KTPA"), "KXXX": obs("KXXX", wx=[wx], **kw)}
    return inputs(obs_by_icao=m, station_coords={**COORDS, "KXXX": (lat, lon)})


@pytest.mark.parametrize(
    ("dist", "wx", "color"),
    [
        (19, "TSRA", "red"),
        (24, "TSRA", "red"),  # plain TS: storm within ~5 mi of the station (FMH-1)
        (26, "TSRA", "green"),
        (29, "VCTS", "red"),  # vicinity may reach 10 mi closer
        (31, "VCTS", "green"),
    ],
)
def test_neighbour_ts(dist: float, wx: str, color: Color) -> None:
    s = evaluate_segment(_neighbour(dist, wx))
    assert s.color == color
    if color == "red":
        assert _ids(s) == {"TS_WITHIN_20"}
        assert "KXXX" in s.hits[0].message
        assert s.missing_stations == []  # a neighbour is never "missing"


def test_neighbour_stale_or_uncoordinated_ignored() -> None:
    assert evaluate_segment(_neighbour(5, age_min=120)).color == "green"
    m = {"KLAL": obs("KLAL"), "KTPA": obs("KTPA"), "KXXX": obs("KXXX", wx=["TS"])}
    assert evaluate_segment(inputs(obs_by_icao=m)).color == "green"


# ------------------------------------------------------------------ hazard polygons
@pytest.mark.parametrize(
    ("dist", "color"),
    [(None, "red"), (10, "red"), (19, "red"), (25, "green")],
)
def test_hazard_polygon(dist: float | None, color: Color) -> None:
    if dist is None:
        geom = square(MID_LAT, MID_LON)  # over the segment
    else:
        lat, lon = geo.destination_point(MID_LAT, MID_LON, 0, dist)
        geom = square(lat, lon, 0.001)
    s = evaluate_segment(inputs(hazards=[hazard(geom)]))
    assert s.color == color
    if color == "red":
        h = s.hits[0]
        assert h.rule_id == "TS_WITHIN_20"
        assert h.fact_ids == [fact_ids.hazard("cwa", "ZJX-101")]
        assert h.message.startswith("thunderstorm area CWA ZJX-101 ")


def test_hazard_message_within() -> None:
    lat, lon = geo.destination_point(MID_LAT, MID_LON, 0, 10)
    s = evaluate_segment(inputs(hazards=[hazard(square(lat, lon, 0.001))]))
    assert s.hits[0].message == "thunderstorm area CWA ZJX-101 within 20 mi"


def test_non_ts_or_expired_hazard_ignored() -> None:
    geom = square(MID_LAT, MID_LON)
    ifr = hazard(geom, kind="ifr").model_copy(update={"feed": "gairmet"})
    assert evaluate_segment(inputs(hazards=[ifr])).color == "green"
    expired = hazard(geom).model_copy(update={"valid_to": T0 - timedelta(minutes=1)})
    future = hazard(geom).model_copy(update={"valid_from": T0 + timedelta(minutes=1)})
    assert evaluate_segment(inputs(hazards=[expired, future])).color == "green"
    current = hazard(geom).model_copy(
        update={"valid_from": T0 - timedelta(hours=1), "valid_to": T0 + timedelta(hours=1)}
    )
    assert evaluate_segment(inputs(hazards=[current])).color == "red"


def test_bad_hazard_geometry_fails_red() -> None:
    s = evaluate_segment(inputs(hazards=[hazard({"type": "Point", "coordinates": [0, 0]})]))
    assert s.color == "red"
    assert s.hits[0].message.startswith("segment pipeline error: ValueError")


# ------------------------------------------------------------------ freshness on segments
def test_one_stale_station_makes_segment_red() -> None:
    m = {"KLAL": obs("KLAL", vis=1), "KTPA": obs("KTPA", age_min=91)}
    s = evaluate_segment(inputs(obs_by_icao=m))
    assert s.color == "red" and s.weather_color == "red"
    assert s.missing_stations == ["KTPA"]
    assert {"NO_DATA", "VIS_LT_3"} == _ids(s)


def test_stale_station_fields_not_evaluated() -> None:
    m = {"KLAL": obs("KLAL", vis=1, age_min=95), "KTPA": obs("KTPA")}
    s = evaluate_segment(inputs(obs_by_icao=m))
    assert _ids(s) == {"NO_DATA"}
    assert s.missing_stations == ["KLAL"]


@pytest.mark.parametrize("feed", ["metar", "cwa", "gairmet", "taf"])
def test_unplugging_each_feed_turns_segment_red(feed: str) -> None:
    s = evaluate_segment(inputs(failed_feeds=frozenset({feed})))
    assert s.color == "red"
    assert "NO_DATA" in _ids(s)
    if feed == "metar":
        assert s.missing_stations == ["KLAL", "KTPA"]


def test_absent_station_and_clr() -> None:
    s = evaluate_segment(inputs(obs_by_icao={"KLAL": obs("KLAL", ceil=None)}))
    assert s.color == "red"
    assert s.missing_stations == ["KTPA"]
    assert evaluate_segment(inputs()).color == "green"


def test_borrowed_flag_passed_through() -> None:
    assert evaluate_segment(inputs(borrowed_station=True)).borrowed_station is True


# ------------------------------------------------------------------ traffic & extra
def _hit(color: Color, rule_id: str = "PIREP_MOD_PLUS") -> RuleHit:
    return RuleHit(
        rule_id=rule_id,  # type: ignore[arg-type]
        color=color,
        message="test hit",
        threshold_source="TEAM DEMO SETTING",
        fact_ids=["F-PIREP-1"],
    )


def test_traffic_and_extra_hits() -> None:
    s = evaluate_segment(inputs(traffic_hits=[_hit("red", "TRAFFIC_IN_ZONE")]))
    assert (s.color, s.weather_color, s.traffic_color) == ("red", "green", "red")
    s = evaluate_segment(inputs(extra_hits=[_hit("yellow")]))
    assert (s.color, s.weather_color, s.traffic_color) == ("yellow", "yellow", "green")
    # a green extra hit cannot make a yellow segment green
    s = evaluate_segment(inputs(p_below_limits=0.5, extra_hits=[_hit("green")]))
    assert s.color == "yellow"


# ------------------------------------------------------------------ fail safe
def test_exception_in_pipeline_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_: Any) -> list[RuleHit]:
        raise RuntimeError("x")

    monkeypatch.setattr(rules, "_weather", boom)
    s = evaluate_segment(inputs())
    assert (s.color, s.weather_color) == ("red", "red")
    assert s.hits[0].rule_id == "NO_DATA"
    assert s.hits[0].message.startswith("segment pipeline error: RuntimeError")
    assert s.missing_stations == ["KLAL", "KTPA"]
    assert s.p_below_limits is None


def test_exception_with_no_stations_still_red() -> None:
    s = evaluate_segment(inputs(stations=[]))
    assert s.color == "red"


def test_weather_hits_public() -> None:
    assert weather_hits(inputs(p_below_limits=None))[0].rule_id == "NO_PREDICTION"


# ------------------------------------------------------------------ properties (rule 3)
colors = st.sampled_from(["green", "yellow", "red"])


@given(st.lists(colors, max_size=6))
def test_combine_is_max_and_commutative(cs: list[Color]) -> None:
    c = combine(*cs)
    assert SEVERITY[c] == max((SEVERITY[x] for x in cs), default=0)
    assert combine(*reversed(cs)) == c


@given(colors, colors, colors)
def test_combine_monotone(a: Color, b: Color, c: Color) -> None:
    assert SEVERITY[combine(a, b)] >= SEVERITY[a]
    assert combine(combine(a, b), c) == combine(a, combine(b, c))
    assert combine() == "green"


obs_strategy = st.builds(
    lambda vis, ceil, sky, wx, age, missing: obs(
        vis=vis, ceil=ceil, sky=sky, wx=wx, age_min=age, missing=missing
    ),
    st.one_of(st.none(), st.floats(0, 15)),
    st.one_of(st.none(), st.integers(0, 12000)),
    st.booleans(),
    st.lists(st.sampled_from(["RA", "BR", "TSRA", "VCTS", "-RA", "FG"]), max_size=2),
    st.floats(-2, 120),
    st.booleans(),
)
hit_strategy = st.builds(
    _hit,
    colors,
    st.sampled_from(["PIREP_MOD_PLUS", "P_BELOW_GT_30", "TS_WITHIN_20"]),
)


@settings(max_examples=200, deadline=None)
@given(
    obs_strategy,
    st.one_of(st.none(), st.floats(0, 1)),
    st.lists(hit_strategy, max_size=4),
    st.lists(hit_strategy, max_size=2),
)
def test_extra_hits_never_lower_severity(
    o: Any, p: float | None, extra: list[RuleHit], traffic: list[RuleHit]
) -> None:
    m = {"KLAL": o.model_copy(update={"icao": "KLAL"}), "KTPA": obs("KTPA")}
    base = evaluate_segment(inputs(obs_by_icao=m, p_below_limits=p, traffic_hits=traffic))
    more = evaluate_segment(
        inputs(obs_by_icao=m, p_below_limits=p, traffic_hits=traffic, extra_hits=extra)
    )
    assert SEVERITY[more.color] >= SEVERITY[base.color]
    assert SEVERITY[more.weather_color] >= SEVERITY[base.weather_color]
    if p is None:
        assert base.color != "green"


def test_any_cwa_area_counts_as_thunderstorm() -> None:
    geom = square(MID_LAT, MID_LON)
    assert evaluate_segment(inputs(hazards=[hazard(geom, kind="unknown")])).color == "red"


def test_green_extra_hits_are_ignored_not_errors() -> None:
    green = RuleHit(
        rule_id="PIREP_MOD_PLUS", color="green", message="x", threshold_source="TEAM DEMO SETTING"
    )
    base = evaluate_segment(inputs())
    s = evaluate_segment(inputs(extra_hits=[green]))
    assert s.color == base.color and all(h.rule_id != "PIREP_MOD_PLUS" for h in s.hits)


def test_feed_failure_hit_has_no_metar_age_threshold() -> None:
    s = evaluate_segment(inputs(failed_feeds=frozenset({"cwa"})))
    feed_hit = next(h for h in s.hits if h.message == "feed cwa failed")
    assert feed_hit.threshold is None and feed_hit.threshold_source == "TEAM DEMO SETTING"


def test_neighbour_ts_message_states_effective_limit() -> None:
    s = evaluate_segment(_neighbour(24, "TSRA"))
    hit = next(h for h in s.hits if h.rule_id == "TS_WITHIN_20")
    assert hit.threshold == 25 and "25 mi" in hit.message


_obs_strategy = st.builds(
    lambda vis, ceil, sky, age, missing, ts: obs(
        "KTPA",
        vis=vis,
        ceil=ceil,
        sky=sky,
        age_min=age,
        missing=missing,
        wx=["TSRA"] if ts else [],
    ),
    st.one_of(st.none(), st.floats(0, 15)),
    st.one_of(st.none(), st.integers(0, 12000)),
    st.booleans(),
    st.floats(-1, 200),
    st.booleans(),
    st.booleans(),
)


@settings(max_examples=300, deadline=None)
@given(_obs_strategy, st.one_of(st.none(), st.floats(0, 1)))
def test_rule2_any_unusable_station_is_red_no_data(o: Any, p: float | None) -> None:
    from skycheck.core.freshness import check_station

    s = evaluate_segment(inputs(obs_by_icao={"KLAL": obs("KLAL"), "KTPA": o}, p_below_limits=p))
    if not check_station(o, T0).ok:
        assert s.color == "red" and "NO_DATA" in _ids(s) and "KTPA" in s.missing_stations
    if p is None:
        assert s.color != "green"


def test_every_fetched_station_has_coordinates() -> None:
    from pathlib import Path

    from skycheck.cycle import load_station_coords
    from skycheck.ingest.aviationweather import STATIONS

    data_dir = Path(__file__).resolve().parents[4] / "data"
    assert set(STATIONS) <= set(load_station_coords(data_dir))


@given(st.floats(min_value=0.0, max_value=1.0))
def test_shown_percent_is_never_on_the_wrong_side_of_a_limit(p: float) -> None:
    from skycheck.core.rules import prediction_pct
    from skycheck.core.thresholds import P_BELOW_RED, P_BELOW_YELLOW

    shown = prediction_pct(p)
    for limit in (P_BELOW_YELLOW.value, P_BELOW_RED.value):
        if p > limit:
            assert shown > limit * 100
        else:
            assert shown <= limit * 100
