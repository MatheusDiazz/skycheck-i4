"""Independent NOAA encoding, publication-time and historical-availability checks."""

from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from models.weather import fetch_guidance as fetch_module
from models.weather.fetch_guidance import guidance_url

from skycheck.clock import FixedClock
from skycheck.ml.weather_features import (
    FEATURE_NAMES,
    FeatureBuilder,
    FeatureError,
    WeatherObservation,
)
from skycheck.ml.weather_guidance import (
    GUIDANCE_EXTRA_FEATURE_NAMES,
    GUIDANCE_FEATURE_NAMES,
    GuidanceForecast,
    GuidanceIndex,
    GuidedFeatureBuilder,
    guidance_hash,
    load_guidance,
    parse_guidance_record,
)

RUN = datetime(2024, 7, 1, 12, tzinfo=UTC)
ISSUE = RUN + timedelta(hours=2)


def raw(**updates: object) -> dict[str, object]:
    return {
        "station": "KLAL",
        "model": "LAV",
        "runtime": "2024-07-01T12:00:00",
        "ftime": "2024-07-01T15:00:00",
        "cig": "8",
        "vis": "7",
        "lp1": "12",
        "cp1": "34",
        **updates,
    }


def forecast(hour: int, **updates: object) -> GuidanceForecast:
    return parse_guidance_record(raw(ftime=f"2024-07-01T{hour:02}:00:00", **updates))


def observations() -> list[WeatherObservation]:
    return [
        WeatherObservation.from_raw(
            "KLAL 011353Z 18010KT 10SM BKN040 29/24 A3000", ISSUE - timedelta(minutes=7), "KLAL"
        )
    ]


def test_category_codes_are_preserved_instead_of_fabricating_feet_and_miles() -> None:
    value = parse_guidance_record(raw())
    assert value.cig_category == 8  # NOAA >12000 ft/unlimited, NOT 800 ft
    assert value.vis_category == 7  # NOAA >6 mi, NOT 0.7 mi
    assert value.lightning_probability == 0.12
    assert value.convection_probability == 0.34
    assert value.runtime == RUN
    assert value.available_at == RUN + timedelta(minutes=90)
    with pytest.raises(FrozenInstanceError):
        value.station = "KTPA"  # type: ignore[misc]


@pytest.mark.parametrize("cig,vis", [(1, 1), (3, 4), (4, 5), (8, 7)])
def test_noaa_category_boundaries_remain_discrete(cig: int, vis: int) -> None:
    value = parse_guidance_record(raw(cig=cig, vis=vis))
    assert value.cig_category == cig and value.vis_category == vis


@pytest.mark.parametrize("missing", [None, "", "M", "NG", 999, "999"])
def test_missing_encodings_are_unknown_not_zero(missing: object) -> None:
    value = parse_guidance_record(raw(cig=missing, vis=missing, lp1=missing, cp1=missing))
    assert not value.usable
    assert all(
        getattr(value, field) is None
        for field in (
            "cig_category",
            "vis_category",
            "lightning_probability",
            "convection_probability",
        )
    )


def test_99_percent_is_valid_while_99_category_is_missing() -> None:
    value = parse_guidance_record(raw(cig=99, vis=99, lp1=99, cp1=100))
    assert value.cig_category is None and value.vis_category is None
    assert value.lightning_probability == 0.99 and value.convection_probability == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("cig", 0),
        ("cig", 9),
        ("cig", 1.5),
        ("vis", 8),
        ("vis", -1),
        ("lp1", -1),
        ("cp1", 101),
        ("cp1", float("nan")),
        ("lp1", True),
        ("model", "GFS"),
        ("station", "KJFK"),
        ("ftime", "2024-07-01T12:00:00"),
        ("ftime", "2024-07-01T15:30:00"),
        ("runtime", "2024-07-01T12:30:00"),
    ],
)
def test_invalid_encodings_cannot_become_valid_features(field: str, value: object) -> None:
    with pytest.raises((FeatureError, ValueError)):
        parse_guidance_record(raw(**{field: value}))


def test_cycle_is_unavailable_until_assumed_90_minute_publication_boundary() -> None:
    index = GuidanceIndex([forecast(14)])
    assert (
        index.bracket("KLAL", RUN + timedelta(minutes=89, seconds=59), RUN + timedelta(hours=2))
        is None
    )
    result = index.bracket("KLAL", RUN + timedelta(minutes=90), RUN + timedelta(hours=2))
    assert result is not None and result.available_at == RUN + timedelta(minutes=90)


def test_fractional_eta_brackets_within_same_issued_cycle() -> None:
    index = GuidanceIndex([forecast(14, cig=4), forecast(15, cig=6)])
    eta = ISSUE + timedelta(minutes=40.5)
    bracket = index.bracket("KLAL", ISSUE, eta)
    assert bracket is not None
    assert bracket.lower.valid_at == ISSUE
    assert bracket.upper.valid_at == ISSUE + timedelta(hours=1)
    assert bracket.lower.runtime == bracket.upper.runtime == RUN
    exact = index.bracket("KLAL", ISSUE, ISSUE)
    assert exact is not None and exact.lower == exact.upper


def test_future_cycle_never_overwrites_issued_guidance() -> None:
    existing = forecast(15, cig=8)
    future = replace(existing, runtime=RUN + timedelta(hours=2), cig_category=1)
    result = GuidanceIndex([future, existing]).bracket("KLAL", ISSUE, existing.valid_at)
    assert result is not None and result.lower == existing


def test_no_fallback_to_older_cycle_when_latest_available_cycle_has_unknown_target() -> None:
    older = replace(forecast(15), runtime=RUN - timedelta(hours=6))
    unknown = GuidanceForecast("KLAL", RUN, older.valid_at)
    assert GuidanceIndex([older, unknown]).bracket("KLAL", ISSUE, older.valid_at) is None


def test_conflicting_duplicates_form_unknown_barrier_regardless_of_order() -> None:
    first = forecast(15)
    conflict = replace(first, cig_category=1)
    for rows in ([first, first, conflict], [conflict, first, first]):
        index = GuidanceIndex(rows)
        assert index.conflicting_count == 1
        assert index.bracket("KLAL", ISSUE, first.valid_at) is None
    assert GuidanceIndex([first, first]).duplicate_count == 1


def test_brackets_cannot_cross_an_unknown_or_absent_hour() -> None:
    for rows in (
        [forecast(14), forecast(16)],
        [forecast(14), GuidanceForecast("KLAL", RUN, RUN + timedelta(hours=3)), forecast(16)],
    ):
        assert GuidanceIndex(rows).bracket("KLAL", ISSUE, ISSUE + timedelta(hours=1)) is None


def test_stale_cycle_is_unavailable_after_eight_hours() -> None:
    row = forecast(20)
    index = GuidanceIndex([row, forecast(21)])
    at = RUN + timedelta(hours=8)
    assert index.bracket("KLAL", at, at) is not None
    assert (
        index.bracket("KLAL", at + timedelta(seconds=1), row.valid_at + timedelta(seconds=1))
        is None
    )


@pytest.mark.parametrize("lead", [-1, 181])
def test_guidance_query_rejects_unsupported_eta(lead: int) -> None:
    with pytest.raises(FeatureError):
        GuidanceIndex([]).bracket("KLAL", ISSUE, ISSUE + timedelta(minutes=lead))


def test_optional_missing_guidance_keeps_observation_features_identical() -> None:
    base = FeatureBuilder(observations()).build("KLAL", ISSUE, 40.5)
    result = GuidedFeatureBuilder(observations(), GuidanceIndex([])).build("KLAL", ISSUE, 40.5)
    assert base is not None and result is not None
    assert result.values[: len(FEATURE_NAMES)] == base.values
    assert result.source_times == base.source_times
    assert result.values[len(FEATURE_NAMES)] == 0
    assert all(math.isnan(value) for value in result.values[len(FEATURE_NAMES) + 1 :])
    assert len(result.values) == len(GUIDANCE_FEATURE_NAMES) == 60
    assert GuidedFeatureBuilder([], GuidanceIndex([])).build("KLAL", ISSUE, 40.5) is None


def test_guidance_features_preserve_base_values_and_count_only_issued_source_time() -> None:
    builder = GuidedFeatureBuilder(observations(), GuidanceIndex([forecast(14), forecast(15)]))
    result = builder.build("KLAL", ISSUE, 40.5)
    assert result is not None
    values = dict(
        zip(GUIDANCE_EXTRA_FEATURE_NAMES, result.values[len(FEATURE_NAMES) :], strict=True)
    )
    assert values["guidance_available"] == 1
    assert values["guidance_age_minutes"] == 120
    assert values["guidance_lower_offset_minutes"] == 40.5
    assert values["guidance_upper_offset_minutes"] == 19.5
    assert values["guidance_upper_lightning_probability"] == 0.12
    assert RUN + timedelta(minutes=90) in result.source_times
    assert max(result.source_times) <= ISSUE
    assert result.valid_at not in result.source_times


def write_csv(path: Path, rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(raw()))
        writer.writeheader()
        writer.writerows(rows)
    return path


def test_csv_and_json_preserve_same_records_and_exact_byte_hash_changes(tmp_path: Path) -> None:
    csv_path = write_csv(tmp_path / "guidance.csv", [raw()])
    json_path = tmp_path / "guidance.json"
    json_path.write_text(json.dumps({"data": [raw()]}), encoding="utf-8")
    assert load_guidance(csv_path).records == load_guidance(json_path).records
    initial = guidance_hash(csv_path)
    csv_path.write_bytes(csv_path.read_bytes() + b"\n")
    assert guidance_hash(csv_path) != initial
    assert guidance_hash([csv_path, json_path]) == guidance_hash([json_path, csv_path])


def test_invalid_timed_fields_create_unknown_barrier_instead_of_laundering_old_record(
    tmp_path: Path,
) -> None:
    history = load_guidance(write_csv(tmp_path / "guidance.csv", [raw(), raw(cig=9999)]))
    assert history.quality["invalid_rows"] == 1
    index = GuidanceIndex(history.records)
    assert index.bracket("KLAL", ISSUE, RUN + timedelta(hours=3)) is None


def test_untimed_or_unknown_station_archive_cannot_be_silently_accepted(tmp_path: Path) -> None:
    with pytest.raises((FeatureError, ValueError)):
        load_guidance(write_csv(tmp_path / "guidance.csv", [raw(runtime="bad")]))
    with pytest.raises(FeatureError):
        GuidanceIndex([]).bracket("KJFK", ISSUE, ISSUE)


def test_downloader_uses_one_station_and_explicit_utc_archive_dates() -> None:
    url = guidance_url("KLAL", date(2022, 11, 1), date(2024, 11, 1))
    assert "model=LAV" in url and "station=KLAL" in url and "format=csv" in url
    assert "2022-11-01T00%3A00Z" in url
    with pytest.raises(ValueError):
        guidance_url("KJFK", date(2022, 11, 1), date(2024, 11, 1))


def test_downloader_records_nine_independent_hashes_and_throttles_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []
    sleeps: list[float] = []

    def response(request: httpx.Request) -> httpx.Response:
        station = request.url.params["station"]
        requested.append(station)
        payload = (
            "station,model,runtime,ftime,cig,vis,lp1,cp1\n"
            f"{station},LAV,2024-07-01T12:00:00,2024-07-01T15:00:00,8,7,12,34\n"
        )
        return httpx.Response(200, text=payload)

    original_client = httpx.Client
    monkeypatch.setattr(
        fetch_module.httpx,
        "Client",
        lambda **kwargs: original_client(transport=httpx.MockTransport(response), **kwargs),
    )
    monkeypatch.setattr(fetch_module.time, "sleep", sleeps.append)
    manifest = fetch_module.fetch_guidance(
        date(2022, 11, 1), date(2024, 11, 1), tmp_path, clock=FixedClock(ISSUE)
    )
    assert len(requested) == len(set(requested)) == 9
    assert len(sleeps) == 8 and all(0 <= delay <= 1.1 for delay in sleeps)
    assert manifest["retrieved_at"] == ISSUE.isoformat()
    saved = json.loads((tmp_path / "lamp_manifest_20221101_20241101.json").read_text())
    assert saved == manifest
    for record in saved["files"]:
        contents = (tmp_path / record["file"]).read_bytes()
        assert record["sha256"] == hashlib.sha256(contents).hexdigest()
        assert record["bytes"] == len(contents) and record["rows"] == 1
    assert len(load_guidance(sorted(tmp_path.glob("lamp_K*.csv"))).records) == 9


def test_downloader_never_publishes_empty_guidance_as_a_successful_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_client = httpx.Client
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text="station,model,runtime,ftime\n")
    )
    monkeypatch.setattr(
        fetch_module.httpx,
        "Client",
        lambda **kwargs: original_client(transport=transport, **kwargs),
    )
    with pytest.raises(ValueError, match="no archived LAMP guidance"):
        fetch_module.fetch_guidance(
            date(2022, 11, 1), date(2024, 11, 1), tmp_path, clock=FixedClock(ISSUE)
        )
    assert not list(tmp_path.glob("lamp_manifest*.json"))
