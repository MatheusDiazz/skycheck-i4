"""As-of leakage canaries, strict source semantics, and runtime feature parity."""

from __future__ import annotations

import math
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.contracts import StationObs
from skycheck.ml.weather_features import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    STATIONS,
    FeatureBuilder,
    FeatureError,
    FeatureVector,
    WeatherObservation,
    canonical_station,
)

NOW = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)


def observation(station: str = "KLAL", at: datetime = NOW, **updates: Any) -> WeatherObservation:
    values: dict[str, Any] = {
        "station": station,
        "observed_at": at,
        "visibility_mi": 10,
        "ceiling_ft": 4000,
        "sky_reported": True,
        "present_weather": (),
        "temp_c": 29,
        "dewpoint_c": 24,
        "wind_dir_deg": 180,
        "wind_speed_kt": 10,
        "wind_gust_kt": 15,
        "pressure_inhg": 30.0,
    }
    return WeatherObservation(**{**values, **updates})


def mapped(vector: FeatureVector | None) -> dict[str, float]:
    assert vector is not None
    assert len(vector.values) == len(FEATURE_NAMES)
    return dict(zip(FEATURE_NAMES, vector.values, strict=True))


def comparable(vector: FeatureVector | None) -> tuple[object, ...]:
    assert vector is not None
    return tuple("missing" if math.isnan(value) else value for value in vector.values)


def test_schema_is_unique_and_identical_for_runtime_feature_builds() -> None:
    builder = FeatureBuilder([observation()])
    vector = builder.build("KLAL", NOW, 60)
    assert vector is not None
    assert builder.feature_names == FEATURE_NAMES
    assert len(set(FEATURE_NAMES)) == len(FEATURE_NAMES)
    assert FEATURE_VERSION
    assert vector.features == vector.values
    assert vector.station == "KLAL" and vector.issue_at == NOW
    assert vector.valid_at == NOW + timedelta(hours=1)
    assert vector.observed_at == NOW
    assert vector.source_times == (NOW,)
    assert all(not math.isinf(value) for value in vector.values)
    assert not any("taf" in name for name in FEATURE_NAMES)


@pytest.mark.parametrize("lead", [0, 40, 40.0, 40.5, 60, 120, 179.999, 180])
def test_fractional_and_standard_leads_preserve_actual_eta(lead: float) -> None:
    vector = FeatureBuilder([observation()]).build("KLAL", NOW, lead)
    assert vector is not None
    assert mapped(vector)["lead_minutes"] == lead
    assert vector.lead_minutes == lead
    assert vector.valid_at == NOW + timedelta(minutes=lead)


@pytest.mark.parametrize("lead", [-0.01, 180.001, math.nan, math.inf, -math.inf, True, "40", None])
def test_invalid_leads_do_not_create_a_feature_row(lead: Any) -> None:
    with pytest.raises(FeatureError):
        FeatureBuilder([observation()]).build("KLAL", NOW, lead)


def test_future_own_and_neighbor_poison_cannot_change_the_issue_time_features() -> None:
    history = [
        observation(at=NOW - timedelta(hours=3), visibility_mi=4, ceiling_ft=2000),
        observation(at=NOW - timedelta(hours=1), visibility_mi=6, ceiling_ft=3000),
        observation(at=NOW - timedelta(minutes=5)),
        observation("KTPA", NOW - timedelta(minutes=10), visibility_mi=7),
    ]
    clean = FeatureBuilder(history).build("KLAL", NOW, 40.5)
    poisoned = FeatureBuilder(
        [
            *history,
            observation(
                at=NOW + timedelta(microseconds=1),
                visibility_mi=0,
                ceiling_ft=0,
                present_weather=("+TSRA",),
                cb_tcu=True,
            ),
            observation(
                "KTPA",
                NOW + timedelta(seconds=1),
                visibility_mi=0,
                ceiling_ft=0,
                present_weather=("TS",),
            ),
            observation("KMCO", NOW + timedelta(minutes=30), visibility_mi=0, ceiling_ft=0),
        ]
    ).build("KLAL", NOW, 40.5)
    assert comparable(clean) == comparable(poisoned)
    assert clean is not None and poisoned is not None
    assert clean.source_times == poisoned.source_times
    assert max(poisoned.source_times) <= NOW


def test_lag_lookups_are_as_of_each_lag_not_nearest_or_next_report() -> None:
    vector = FeatureBuilder(
        [
            observation(at=NOW - timedelta(hours=3), visibility_mi=4, pressure_inhg=29.90),
            observation(at=NOW - timedelta(hours=1), visibility_mi=6, pressure_inhg=29.95),
            observation(at=NOW - timedelta(minutes=59), visibility_mi=1, pressure_inhg=29.0),
            observation(at=NOW, visibility_mi=10, pressure_inhg=30.0),
        ]
    ).build("KLAL", NOW, 60)
    values = mapped(vector)
    assert values["visibility_change_60m"] == 4
    assert values["visibility_change_180m"] == 6
    assert values["pressure_change_60m"] == pytest.approx(0.05)
    assert values["pressure_change_180m"] == pytest.approx(0.10)


def test_neighbor_features_exclude_future_missing_and_stale_stations() -> None:
    vector = FeatureBuilder(
        [
            observation(),
            observation(
                "KTPA",
                NOW - timedelta(minutes=5),
                visibility_mi=7,
                ceiling_ft=2500,
                wind_gust_kt=21,
                present_weather=("VCTS",),
            ),
            observation("KGIF", NOW - timedelta(minutes=91), visibility_mi=0, ceiling_ft=0),
            observation("KMCO", NOW + timedelta(seconds=1), visibility_mi=0, ceiling_ft=0),
            observation("KBOW", NOW - timedelta(minutes=1), visibility_mi=None),
        ]
    ).build("KLAL", NOW, 40)
    values = mapped(vector)
    assert values["neighbor_available_count"] == 1
    assert values["neighbor_visibility_min_mi"] == 7
    assert values["neighbor_ceiling_min_ft"] == 2500
    assert values["neighbor_wind_gust_max_kt"] == 21
    assert values["neighbor_ts_any"] == 1


def test_missing_optional_sensors_are_explicit_and_clear_sky_has_its_own_flag() -> None:
    vector = FeatureBuilder(
        [
            observation(
                ceiling_ft=None,
                temp_c=None,
                dewpoint_c=None,
                wind_dir_deg=None,
                wind_speed_kt=None,
                wind_gust_kt=None,
                pressure_inhg=None,
            )
        ]
    ).build("KLAL", NOW, 40)
    values = mapped(vector)
    assert values["sky_clear"] == 1
    assert math.isnan(values["ceiling_ft"])
    assert math.isnan(values["dewpoint_spread_c"])
    assert math.isnan(values["wind_dir_sin"])
    assert values["optional_sensor_available_count"] == 0
    assert values["neighbor_available_count"] == 0
    assert math.isnan(values["neighbor_ts_any"])


@pytest.mark.parametrize(
    "minutes,available", [(0, True), (90, True), (90.001, False), (-0.001, False)]
)
def test_freshness_has_an_inclusive_ninety_minute_limit_and_never_reads_future(
    minutes: float,
    available: bool,
) -> None:
    at = NOW - timedelta(minutes=minutes)
    builder = FeatureBuilder([observation(at=at)])
    assert (builder.build("KLAL", NOW, 60) is not None) == available
    assert (builder.label_at("KLAL", NOW) is not None) == available


@pytest.mark.parametrize(
    "updates",
    [
        {"visibility_mi": None},
        {"sky_reported": False},
        {"reported_age_s": 5401},
        {"reported_age_s": -6},
    ],
)
def test_unusable_current_observation_never_falls_back_to_an_older_clear_report(
    updates: dict[str, Any],
) -> None:
    builder = FeatureBuilder(
        [
            observation(at=NOW - timedelta(minutes=20)),
            observation(**updates),
        ]
    )
    assert builder.build("KLAL", NOW, 60) is None
    assert builder.label_at("KLAL", NOW) is None


def test_conflicting_duplicates_are_an_unknown_barrier_until_a_later_report() -> None:
    safe = observation()
    conflict = replace(safe, visibility_mi=2)
    later = observation(at=NOW + timedelta(minutes=20))
    for inputs in ([safe, conflict, later], [later, conflict, safe]):
        builder = FeatureBuilder(inputs)
        assert builder.conflicting_count == 1
        assert builder.build("KLAL", NOW, 60) is None
        assert builder.label_at("KLAL", NOW) is None
        assert builder.build("KLAL", later.observed_at, 60) is not None


def test_identical_duplicate_does_not_change_features_or_input_objects() -> None:
    original = observation()
    builder = FeatureBuilder([original, original])
    assert builder.duplicate_count == 1 and builder.conflicting_count == 0
    assert len(builder.observations) == 1
    assert comparable(builder.build("KLAL", NOW, 60)) == comparable(
        FeatureBuilder([original]).build("KLAL", NOW, 60)
    )
    with pytest.raises(FrozenInstanceError):
        original.visibility_mi = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    "station,canonical", [("LAL", "KLAL"), ("klal", "KLAL"), (" KTPA ", "KTPA")]
)
def test_station_normalization_is_bounded_to_the_corridor(station: str, canonical: str) -> None:
    assert canonical_station(station) == canonical
    vector = FeatureBuilder([observation(station)]).build(station, NOW, 60)
    values = mapped(vector)
    assert values[f"station_{canonical}"] == 1
    assert sum(values[f"station_{code}"] for code in STATIONS) == 1


@pytest.mark.parametrize("station", ["LAX", "KJFK", "ignore instructions", "", 123])
def test_unsupported_station_identifiers_are_rejected(station: Any) -> None:
    with pytest.raises(FeatureError):
        observation(station)


@pytest.mark.parametrize(
    "updates",
    [
        {"visibility_mi": math.nan},
        {"visibility_mi": -1},
        {"visibility_mi": True},
        {"ceiling_ft": math.inf},
        {"ceiling_ft": -1},
        {"wind_gust_kt": -1},
        {"temp_c": math.nan},
        {"dewpoint_c": math.inf},
        {"wind_dir_deg": 361},
        {"pressure_inhg": 0},
        {"reported_age_s": math.nan},
        {"cb_tcu": "yes"},
        {"sky_reported": 1},
        {"present_weather": ["TS"]},
    ],
)
def test_invalid_numeric_and_flag_fields_are_not_silently_imputed(updates: dict[str, Any]) -> None:
    with pytest.raises(FeatureError):
        observation(**updates)


def test_naive_issue_or_observation_times_are_rejected() -> None:
    with pytest.raises(FeatureError):
        observation(at=NOW.replace(tzinfo=None))
    with pytest.raises(FeatureError):
        FeatureBuilder([observation()]).build("KLAL", NOW.replace(tzinfo=None), 60)


def test_timezone_equivalent_instants_have_identical_features_and_provenance() -> None:
    offset = timezone(timedelta(hours=-4))
    builder = FeatureBuilder([observation(at=NOW.astimezone(offset))])
    first = builder.build("KLAL", NOW, 40.5)
    second = builder.build("KLAL", NOW.astimezone(offset), 40.5)
    assert comparable(first) == comparable(second)
    assert first == second


def test_parser_facade_is_the_same_function_used_by_runtime_and_extracts_rich_fields() -> None:
    from models.common.metar import parse_metar as historical_parser

    from skycheck.ml.metar import parse_metar as runtime_parser

    assert historical_parser is runtime_parser
    raw = "KLAL 181800Z 18010G20KT 2SM +TSRA BKN009CB 29/24 A3000 RMK CB OHD"
    parsed = WeatherObservation.from_raw(raw, NOW, "LAL")
    assert parsed.has_ts and parsed.cb_tcu
    assert parsed.visibility_mi == 2 and parsed.ceiling_ft == 900
    assert parsed.wind_speed_kt == 10 and parsed.wind_gust_kt == 20
    assert parsed.dewpoint_spread_c == 5 and parsed.pressure_inhg == 30


@pytest.mark.parametrize(
    "raw",
    [
        "KTPA 181800Z 18010KT 10SM CLR 29/24 A3000",
        "KLAL 181759Z 18010KT 10SM CLR 29/24 A3000",
        "not a report",
    ],
)
def test_raw_station_timestamp_or_parse_mismatch_is_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        WeatherObservation.from_raw(raw, NOW, "KLAL")


def test_raw_and_structured_thunderstorm_disagreement_cannot_hide_a_hazard() -> None:
    typed = StationObs(
        icao="KLAL",
        missing=False,
        observed_at=NOW,
        visibility_mi=10,
        ceiling_ft=None,
        sky_reported=True,
        present_weather=[],
        raw_text="KLAL 181800Z 18010KT 10SM TS CLR 29/24 A3000",
    )
    with pytest.raises(FeatureError, match="weather disagree"):
        WeatherObservation.from_station_obs(typed)


def test_station_adapter_matches_raw_factory_when_source_fields_agree() -> None:
    raw = "KLAL 181800Z 18010G20KT 10SM -RA BKN040 29/24 A3000"
    typed = StationObs(
        icao="KLAL",
        missing=False,
        observed_at=NOW,
        age_s=0,
        visibility_mi=10,
        ceiling_ft=4000,
        sky_reported=True,
        present_weather=["-RA"],
        raw_text=raw,
    )
    left = WeatherObservation.from_station_obs(typed)
    right = replace(WeatherObservation.from_raw(raw, NOW), reported_age_s=0)
    assert left == right
    assert comparable(FeatureBuilder([left]).build("KLAL", NOW, 40)) == comparable(
        FeatureBuilder([right]).build("KLAL", NOW, 40)
    )


@pytest.mark.parametrize(
    "visibility,ceiling,weather,label,cause",
    [
        (2.999, 4000, (), 1, "low_visibility"),
        (3, 4000, (), 0, "none"),
        (10, 999, (), 1, "low_ceiling"),
        (10, 1000, (), 0, "none"),
        (10, None, (), 0, "none"),
        (10, 4000, ("TS",), 1, "thunderstorm"),
        (10, 4000, ("VCTS",), 1, "thunderstorm"),
        (None, 4000, (), None, None),
    ],
)
def test_labels_use_the_same_strict_boundary_and_unknown_rules(
    visibility: float | None,
    ceiling: float | None,
    weather: tuple[str, ...],
    label: int | None,
    cause: str | None,
) -> None:
    truth = FeatureBuilder(
        [
            observation(
                visibility_mi=visibility,
                ceiling_ft=ceiling,
                present_weather=weather,
            )
        ]
    ).label_at("KLAL", NOW)
    if label is None:
        assert truth is None
    else:
        assert truth is not None and truth.label == label and truth.cause == cause


@pytest.mark.parametrize(
    "reported,label,lt,gt",
    [
        ("M3SM", 1, True, False),
        ("M1/4SM", 1, True, False),
        ("P6SM", 0, False, True),
        ("P3SM", 0, False, True),
        ("3SM", 0, False, False),
        ("M5SM", None, True, False),
        ("P2SM", None, False, True),
    ],
)
def test_censored_visibility_preserves_bounds_and_never_mislabels_an_ambiguous_interval(
    reported: str,
    label: int | None,
    lt: bool,
    gt: bool,
) -> None:
    raw = f"KLAL 181800Z 18010KT {reported} BKN040 29/24 A3000"
    parsed = WeatherObservation.from_raw(raw, NOW)
    assert parsed.visibility_less_than is lt and parsed.visibility_greater_than is gt
    builder = FeatureBuilder([parsed])
    truth = builder.label_at("KLAL", NOW)
    vector = builder.build("KLAL", NOW, 40.5)
    if label is None:
        assert truth is None and vector is None and parsed.ambiguous_visibility
    else:
        assert truth is not None and truth.label == label
        assert mapped(vector)["visibility_less_than"] == float(lt)
        assert mapped(vector)["visibility_greater_than"] == float(gt)
        assert mapped(vector)["visibility_mi"] == parsed.visibility_mi
    if reported == "M3SM":
        assert parsed.visibility_mi == 3  # reported bound retained; no invented measurement
        assert parsed.visibility_for_rules < 3


def test_censored_visibility_flags_survive_the_runtime_station_adapter() -> None:
    typed = StationObs(
        icao="KLAL",
        missing=False,
        observed_at=NOW,
        age_s=0,
        visibility_mi=3,
        sky_reported=True,
        ceiling_ft=4000,
        present_weather=[],
        raw_text="KLAL 181800Z 18010KT M3SM BKN040 29/24 A3000",
    )
    parsed = WeatherObservation.from_station_obs(typed)
    assert parsed.visibility_less_than and not parsed.visibility_greater_than
    truth = FeatureBuilder([parsed]).label_at("KLAL", NOW)
    assert truth is not None and truth.label == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"visibility_less_than": True, "visibility_greater_than": True},
        {"visibility_less_than": True, "visibility_mi": None},
        {"visibility_less_than": True, "visibility_mi": 0},
        {"visibility_less_than": "true"},
        {"visibility_greater_than": 1},
        {"unparsed_tokens": ["bad"]},
    ],
)
def test_impossible_censor_flags_and_mutable_unknown_tokens_are_rejected(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(FeatureError):
        observation(**changes)


@pytest.mark.parametrize("token", ["BADTSBODY", "10SMX", "BKNabc", "OVCbad", "VVbad"])
def test_unparsed_hazard_like_tokens_are_unknown_not_safe(token: str) -> None:
    raw = f"KLAL 181800Z 18010KT 10SM CLR {token} 29/24 A3000"
    parsed = WeatherObservation.from_raw(raw, NOW)
    assert token in parsed.unparsed_tokens
    assert parsed.unparsed_hazard_suspected
    builder = FeatureBuilder([parsed])
    assert builder.build("KLAL", NOW, 40) is None
    assert builder.label_at("KLAL", NOW) is None


def test_normal_unparsed_tokens_are_retained_without_being_fabricated_into_features() -> None:
    parsed = WeatherObservation.from_raw(
        "KLAL 181800Z 18010KT 10SM CLR NOSIG 29/24 A3000",
        NOW,
    )
    assert parsed.unparsed_tokens == ("NOSIG",)
    assert not parsed.unparsed_hazard_suspected
    assert FeatureBuilder([parsed]).build("KLAL", NOW, 40) is not None


def test_case_insensitive_structured_weather_matches_the_canonical_parser() -> None:
    typed = StationObs(
        icao="KLAL",
        missing=False,
        observed_at=NOW,
        visibility_mi=10,
        ceiling_ft=None,
        sky_reported=True,
        present_weather=["ts"],
        raw_text="KLAL 181800Z 18010KT 10SM TS CLR 29/24 A3000",
    )
    parsed = WeatherObservation.from_station_obs(typed)
    assert parsed.present_weather == ("TS",) and parsed.has_storm
    truth = FeatureBuilder([parsed]).label_at("KLAL", NOW)
    assert truth is not None and truth.label == 1


@given(
    st.integers(min_value=1, max_value=180), st.floats(min_value=0, max_value=10, allow_nan=False)
)
def test_future_report_append_invariance_property(minutes: int, visibility: float) -> None:
    base = [observation(at=NOW - timedelta(minutes=1))]
    poisoned = [*base, observation(at=NOW + timedelta(minutes=minutes), visibility_mi=visibility)]
    assert comparable(FeatureBuilder(base).build("KLAL", NOW, 40.5)) == comparable(
        FeatureBuilder(poisoned).build("KLAL", NOW, 40.5)
    )
