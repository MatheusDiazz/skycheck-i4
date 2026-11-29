"""Native-artifact integrity, release gating, horizon correctness and safe inference."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import xgboost as xgb

from skycheck.contracts import SegmentInfo
from skycheck.ml.weather_features import (
    FEATURE_NAMES,
    FEATURE_VERSION,
    FeatureBuilder,
    WeatherObservation,
)
from skycheck.ml.weather_model import (
    CALIBRATION_EPSILON,
    WeatherModel,
    WeatherModelMetadata,
    calibrated_probability,
    load_weather_model,
)

NOW = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)


def test_model_selected_using_future_information_cannot_predict_an_earlier_issue(
    tmp_path: Path,
) -> None:
    directory = bundle(tmp_path / "future-trained")
    write_metadata(
        directory, validation_end=NOW + timedelta(days=1), test_end=NOW + timedelta(days=2)
    )
    model = load_weather_model(directory, allow_unreleased=True)
    assert model is not None
    features = FeatureBuilder(
        [
            WeatherObservation(
                "KLAL",
                NOW,
                visibility_mi=10,
                ceiling_ft=4000,
                sky_reported=True,
            )
        ]
    )
    assert model.predict_station("KLAL", issue_at=NOW, valid_at=NOW, features=features) is None


def metadata(path: Path) -> WeatherModelMetadata:
    return WeatherModelMetadata.model_validate_json((path / "metadata.json").read_bytes())


def write_metadata(path: Path, **updates: Any) -> WeatherModelMetadata:
    values = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
    values.update(updates)
    model = WeatherModelMetadata.model_validate(values)
    (path / "metadata.json").write_text(model.model_dump_json(indent=2), encoding="utf-8")
    return model


def bundle(path: Path, *, objective: str = "binary:logistic") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    values = np.zeros((16, len(FEATURE_NAMES)), dtype=np.float32)
    labels = np.array([0] * 8 + [1] * 8, dtype=np.float32)
    values[8:, 0] = 1
    values[:, FEATURE_NAMES.index("lead_minutes")] = np.tile([0, 60, 120, 180], 4)
    booster = xgb.train(
        {
            "objective": objective,
            "max_depth": 2,
            "eta": 0.3,
            "min_child_weight": 1,
            "seed": 13,
            "nthread": 1,
            "base_score": 0.5,
        },
        xgb.DMatrix(values, label=labels, feature_names=list(FEATURE_NAMES)),
        num_boost_round=8,
    )
    model_file = path / "weather-v1.json"
    booster.save_model(model_file)
    meta = WeatherModelMetadata(
        model_version="v1",
        model_file=model_file.name,
        model_sha256=hashlib.sha256(model_file.read_bytes()).hexdigest(),
        feature_version=FEATURE_VERSION,
        feature_names=FEATURE_NAMES,
        data_sha256="a" * 64,
        data_kind="synthetic",
        train_start=datetime(2024, 11, 1, tzinfo=UTC),
        train_end=datetime(2025, 11, 1, tzinfo=UTC),
        validation_end=datetime(2026, 5, 1, tzinfo=UTC),
        test_end=datetime(2026, 11, 1, tzinfo=UTC),
        created_at=NOW,
        seed=13,
        xgboost_version=xgb.__version__,
    )
    (path / "metadata.json").write_text(meta.model_dump_json(indent=2), encoding="utf-8")
    return path


@pytest.fixture
def candidate(tmp_path: Path) -> Path:
    return bundle(tmp_path / "bundle")


class FakeFeatures:
    feature_names = FEATURE_NAMES

    def __init__(self, *, missing: set[str] | None = None, update: dict[str, Any] | None = None):
        self.missing = missing or set()
        self.update = update or {}
        self.requested: list[tuple[str, datetime, float]] = []

    def build(self, station: str, issue_at: datetime, lead_minutes: float):
        self.requested.append((station, issue_at, lead_minutes))
        if station in self.missing:
            return None
        values = [0.0] * len(FEATURE_NAMES)
        values[FEATURE_NAMES.index("lead_minutes")] = lead_minutes
        values[FEATURE_NAMES.index("visibility_mi")] = 10
        values[FEATURE_NAMES.index("ceiling_ft")] = 4000
        values[FEATURE_NAMES.index("observation_age_minutes")] = 5
        values[FEATURE_NAMES.index(f"station_{station}")] = 1
        data = dict(
            station=station,
            issue_at=issue_at,
            valid_at=issue_at + timedelta(minutes=lead_minutes),
            lead_minutes=lead_minutes,
            observed_at=issue_at - timedelta(minutes=5),
            source_times=(issue_at - timedelta(minutes=5),),
            values=tuple(values),
        )
        data.update(self.update)
        return SimpleNamespace(**data)


class FakeBooster:
    def __init__(self, value: Any = 0.2, *, contributions: Any = None):
        self.value = value
        self.contributions = contributions
        self.leads: list[float] = []

    def predict(self, matrix: xgb.DMatrix, *, pred_contribs: bool = False):
        if pred_contribs:
            if isinstance(self.contributions, Exception):
                raise self.contributions
            return (
                np.zeros((1, len(FEATURE_NAMES) + 1))
                if self.contributions is None
                else self.contributions
            )
        self.leads.append(
            float(matrix.get_data().toarray()[0, FEATURE_NAMES.index("lead_minutes")])
        )
        if isinstance(self.value, Exception):
            raise self.value
        return np.asarray([self.value])


def model(path: Path, *, value: Any = 0.2, contributions: Any = None) -> WeatherModel:
    loaded = load_weather_model(path, allow_unreleased=True)
    assert loaded is not None
    loaded._booster = FakeBooster(value, contributions=contributions)  # type: ignore[assignment]
    return loaded


def predict(loaded: WeatherModel, features: Any = None, *, lead: float = 40):
    return loaded.predict_station(
        "KLAL",
        issue_at=NOW,
        valid_at=NOW + timedelta(minutes=lead),
        features=features or FakeFeatures(),
    )


def approve(path: Path, *, report_approved: bool = True) -> None:
    meta = metadata(path)
    evidence = {
        "model_sha256": meta.model_sha256,
        "data_sha256": meta.data_sha256,
        "feature_version": meta.feature_version,
        "release_gate": {"approved": report_approved},
        "calibration": {"slope": meta.calibration_slope, "intercept": meta.calibration_intercept},
    }
    raw = json.dumps(evidence, sort_keys=True).encode()
    (path / "evaluation.json").write_bytes(raw)
    write_metadata(
        path,
        data_kind="real_iem",
        release_approved=True,
        evaluation_sha256=hashlib.sha256(raw).hexdigest(),
    )


def test_native_roundtrip_and_fact_provenance(candidate: Path) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    first = predict(loaded)
    second = predict(loaded)
    assert first is not None and first == second
    assert 0 <= first.p_below_limits <= 1
    assert first.fact.sim and first.fact.kind == "prediction"
    assert first.fact.source == "SkyCheck weather model v1"
    assert first.fact.observed_at == NOW
    assert first.fact.values["valid_at_utc"] == (NOW + timedelta(minutes=40)).isoformat()
    assert first.fact.values["lead_minutes"] == 40
    assert first.fact.values["p_below_limits"] == first.p_below_limits
    assert first.fact.id.startswith("F-PREDICTION-")
    assert first.fact.values["model_sha256"] == loaded.metadata.model_sha256
    assert first.fact.values["data_sha256"] == loaded.metadata.data_sha256
    assert first.fact.values["feature_version"] == FEATURE_VERSION


def test_default_loader_blocks_candidate_and_synthetic_artifacts(candidate: Path) -> None:
    assert load_weather_model(candidate) is None
    write_metadata(candidate, release_approved=True)
    assert load_weather_model(candidate) is None
    assert load_weather_model(candidate, allow_unreleased=True) is not None


def test_production_release_needs_matching_evaluation(candidate: Path) -> None:
    approve(candidate)
    assert load_weather_model(candidate) is not None
    (candidate / "evaluation.json").write_text("{}", encoding="utf-8")
    assert load_weather_model(candidate) is None


@pytest.mark.parametrize("approved", [False, 1, "true"])
def test_release_report_requires_literal_true(candidate: Path, approved: Any) -> None:
    approve(candidate)
    raw = json.loads((candidate / "evaluation.json").read_bytes())
    raw["release_gate"]["approved"] = approved
    content = json.dumps(raw).encode()
    (candidate / "evaluation.json").write_bytes(content)
    write_metadata(candidate, evaluation_sha256=hashlib.sha256(content).hexdigest())
    assert load_weather_model(candidate) is None


@pytest.mark.parametrize("field", ["model_sha256", "data_sha256", "feature_version"])
def test_release_report_identity_must_match(candidate: Path, field: str) -> None:
    approve(candidate)
    evidence = json.loads((candidate / "evaluation.json").read_bytes())
    evidence[field] = "wrong"
    raw = json.dumps(evidence).encode()
    (candidate / "evaluation.json").write_bytes(raw)
    write_metadata(candidate, evaluation_sha256=hashlib.sha256(raw).hexdigest())
    assert load_weather_model(candidate) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"feature_version": "old"},
        {"feature_names": list(reversed(FEATURE_NAMES))},
        {"xgboost_version": "0.0.0"},
        {"model_sha256": "b" * 64},
        {"feature_names": [FEATURE_NAMES[0]] * len(FEATURE_NAMES)},
        {"model_file": "../weather-v1.json"},
        {"model_file": "model.pkl"},
        {"evaluation_file": "../evaluation.json"},
        {"operating_threshold": 0.6},
        {"train_end": "2024-01-01T00:00:00Z"},
        {"training_leads_minutes": [60, 120]},
        {"release_approved": "true"},
    ],
)
def test_bad_metadata_fails_closed(candidate: Path, changes: dict[str, Any]) -> None:
    values = json.loads((candidate / "metadata.json").read_bytes())
    values.update(changes)
    (candidate / "metadata.json").write_text(json.dumps(values), encoding="utf-8")
    assert load_weather_model(candidate, allow_unreleased=True) is None


def test_missing_and_corrupt_files_return_unavailable(tmp_path: Path, candidate: Path) -> None:
    assert load_weather_model(tmp_path / "missing") is None
    path = candidate / metadata(candidate).model_file
    path.write_text("invalid secret-model-content", encoding="utf-8")
    write_metadata(candidate, model_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert load_weather_model(candidate, allow_unreleased=True) is None


def test_non_probability_objective_is_rejected(tmp_path: Path) -> None:
    candidate = bundle(tmp_path / "regressor", objective="reg:squarederror")
    assert load_weather_model(candidate, allow_unreleased=True) is None


def test_oversized_files_are_rejected(candidate: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("skycheck.ml.weather_model._MAX_MODEL_BYTES", 1)
    assert load_weather_model(candidate, allow_unreleased=True) is None


def test_exact_forty_minute_feature_reaches_model(candidate: Path) -> None:
    loaded = model(candidate)
    features = FakeFeatures()
    result = predict(loaded, features)
    assert result is not None and features.requested == [("KLAL", NOW, 40)]
    assert loaded._booster.leads == [40]  # type: ignore[attr-defined]
    assert result.fact.values["lead_minutes"] == 40


@pytest.mark.parametrize("lead", [40, 40.5])
def test_actual_feature_builder_and_native_booster_preserve_eta(
    candidate: Path, lead: float
) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    original = loaded._booster
    seen: list[float] = []

    class RecordingNativeBooster:
        def predict(self, matrix: xgb.DMatrix, *, pred_contribs: bool = False):
            if not pred_contribs:
                seen.append(
                    float(matrix.get_data().toarray()[0, FEATURE_NAMES.index("lead_minutes")])
                )
            return original.predict(matrix, pred_contribs=pred_contribs)

    loaded._booster = RecordingNativeBooster()  # type: ignore[assignment]
    fresh = WeatherObservation.from_raw(
        "KLAL 260755Z 18008KT 10SM BKN040 24/21 A3000", NOW - timedelta(minutes=5), "KLAL"
    )
    builder = FeatureBuilder([fresh])
    valid_at = NOW + timedelta(minutes=lead)
    vector = builder.build("KLAL", NOW, lead)
    assert vector is not None
    result = loaded.predict_station("KLAL", issue_at=NOW, valid_at=valid_at, features=builder)
    assert result is not None
    assert seen == [lead]
    assert result.fact.values["lead_minutes"] == lead
    assert result.fact.values["valid_at_utc"] == valid_at.isoformat()
    assert vector.valid_at == valid_at
    assert all(source_at <= NOW for source_at in vector.source_times)


@pytest.mark.parametrize("age_seconds", [0, 90 * 60, 90 * 60 + 1])
def test_native_inference_real_feature_builder_freshness_boundary(
    candidate: Path, age_seconds: int
) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    observed = WeatherObservation(
        station="KLAL",
        observed_at=NOW - timedelta(seconds=age_seconds),
        visibility_mi=10,
        ceiling_ft=4000,
        sky_reported=True,
    )
    result = predict(loaded, FeatureBuilder([observed]))
    assert (result is not None) == (age_seconds <= 90 * 60)


def test_native_inference_does_not_read_future_or_reuse_clear_after_unknown(
    candidate: Path,
) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    fresh = WeatherObservation(
        station="KLAL",
        observed_at=NOW - timedelta(minutes=5),
        visibility_mi=10,
        ceiling_ft=4000,
        sky_reported=True,
    )
    future = WeatherObservation(
        station="KLAL",
        observed_at=NOW + timedelta(minutes=1),
        visibility_mi=0,
        ceiling_ft=0,
        sky_reported=True,
        present_weather=("TS",),
    )
    before = predict(loaded, FeatureBuilder([fresh]))
    after = predict(loaded, FeatureBuilder([fresh, future]))
    assert before is not None and before == after
    unknown = WeatherObservation(station="KLAL", observed_at=NOW)
    assert predict(loaded, FeatureBuilder([fresh, unknown])) is None


def test_native_segment_forecast_requires_real_assigned_station_coverage(candidate: Path) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    observations = [
        WeatherObservation(
            station=station,
            observed_at=NOW - timedelta(minutes=5),
            visibility_mi=10,
            ceiling_ft=4000,
            sky_reported=True,
        )
        for station in ("KLAL", "KGIF")
    ]
    segment = SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KGIF"], borrowed_station=True)
    arguments = dict(issue_at=NOW, valid_at=NOW + timedelta(minutes=40.5))
    result = loaded.predict_segment(segment, features=FeatureBuilder(observations), **arguments)
    assert result is not None
    assert {station for station, _ in result.station_probabilities} == {"KLAL", "KGIF"}
    assert result.fact.values["lead_minutes"] == 40.5
    assert (
        loaded.predict_segment(segment, features=FeatureBuilder(observations[:1]), **arguments)
        is None
    )


@pytest.mark.parametrize("lead", [-1, 180.01, 1000])
def test_outside_training_domain_never_predicts(candidate: Path, lead: float) -> None:
    assert predict(model(candidate), lead=lead) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1, RuntimeError("secret")])
def test_invalid_model_probability_never_becomes_green(candidate: Path, value: Any) -> None:
    assert predict(model(candidate, value=value)) is None


@pytest.mark.parametrize(
    "update",
    [
        {"station": "KTPA"},
        {"valid_at": NOW},
        {"issue_at": NOW + timedelta(minutes=1)},
        {"lead_minutes": 0},
        {"observed_at": NOW - timedelta(minutes=91)},
        {"observed_at": NOW + timedelta(seconds=1)},
        {"source_times": ()},
        {"source_times": (NOW + timedelta(seconds=1),)},
        {"values": tuple(float("inf") for _ in FEATURE_NAMES)},
        {"values": (1.0,)},
        {"values": tuple(0.0 for _ in FEATURE_NAMES)},
    ],
)
def test_feature_corruption_or_time_leakage_is_unavailable(
    candidate: Path, update: dict[str, Any]
) -> None:
    assert predict(model(candidate), FakeFeatures(update=update)) is None


@pytest.mark.parametrize(
    ("feature", "invalid"),
    [
        ("visibility_mi", float("nan")),
        ("visibility_mi", -1),
        ("ceiling_ft", float("nan")),
        ("ceiling_ft", -1),
        ("sky_clear", float("nan")),
        ("sky_clear", 2),
        ("sky_clear", 1),  # a reported clear sky cannot carry a numeric ceiling
        ("observation_age_minutes", float("nan")),
        ("observation_age_minutes", 91),
        ("observation_age_minutes", -1),
        ("observation_age_minutes", 0),
        ("station_KLAL", 0),
        ("station_KTPA", 1),
        ("station_KLAL", float("nan")),
        ("ts", float("nan")),
        ("ts", 2),
        ("vcts", -1),
        ("cb_tcu", 0.5),
    ],
)
def test_missing_or_contradictory_essential_features_never_reach_model(
    candidate: Path,
    feature: str,
    invalid: float,
) -> None:
    loaded = model(candidate)
    fake = FakeFeatures()
    vector = fake.build("KLAL", NOW, 40)
    assert vector is not None
    values = list(vector.values)
    values[FEATURE_NAMES.index(feature)] = invalid
    assert predict(loaded, FakeFeatures(update={"values": tuple(values)})) is None
    assert loaded._booster.leads == []  # type: ignore[attr-defined]


def test_optional_missing_sensor_features_and_reported_clear_sky_remain_usable(
    candidate: Path,
) -> None:
    loaded = model(candidate)
    fake = FakeFeatures()
    vector = fake.build("KLAL", NOW, 40)
    assert vector is not None
    values = list(vector.values)
    for name in ("temp_c", "wind_gust_kt", "pressure_inhg", "ceiling_ft"):
        values[FEATURE_NAMES.index(name)] = float("nan")
    values[FEATURE_NAMES.index("sky_clear")] = 1
    assert predict(loaded, FakeFeatures(update={"values": tuple(values)})) is not None


def test_real_builder_unknown_and_stale_history_fail_closed(candidate: Path) -> None:
    loaded = model(candidate)
    assert predict(loaded, FeatureBuilder([])) is None
    old = WeatherObservation.from_raw(
        "KLAL 260600Z 18008KT 10SM BKN040 24/21 A3000", NOW - timedelta(hours=2), "KLAL"
    )
    assert predict(loaded, FeatureBuilder([old])) is None


def test_unknown_station_and_naive_times_are_unavailable(candidate: Path) -> None:
    loaded = model(candidate)
    assert (
        loaded.predict_station("KZZZ", issue_at=NOW, valid_at=NOW, features=FakeFeatures()) is None
    )
    assert (
        loaded.predict_station(
            "KLAL", issue_at=NOW.replace(tzinfo=None), valid_at=NOW, features=FakeFeatures()
        )
        is None
    )


def test_segment_requires_every_assigned_station(candidate: Path) -> None:
    loaded = model(candidate)
    segment = SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KGIF"])
    result = loaded.predict_segment(
        segment, issue_at=NOW, valid_at=NOW + timedelta(minutes=40), features=FakeFeatures()
    )
    assert result is not None and result.p_below_limits == pytest.approx(0.4)
    assert len(result.station_probabilities) == 2
    assert result.fact.values["aggregation"] == "union_bound"
    assert "upper bound" in result.fact.text
    assert (
        loaded.predict_segment(
            segment,
            issue_at=NOW,
            valid_at=NOW + timedelta(minutes=40),
            features=FakeFeatures(missing={"KGIF"}),
        )
        is None
    )


@pytest.mark.parametrize("probability", [0, 0.2, 0.8, 1])
def test_segment_union_bound_is_bounded_and_not_less_cautious(
    candidate: Path, probability: float
) -> None:
    loaded = model(candidate, value=probability)
    segment = SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KGIF", "KBOW"])
    result = loaded.predict_segment(segment, issue_at=NOW, valid_at=NOW, features=FakeFeatures())
    assert result is not None
    assert result.p_below_limits == pytest.approx(min(1, 3 * probability))
    assert probability <= result.p_below_limits <= 1


def test_duplicates_do_not_double_count_station_probability(candidate: Path) -> None:
    loaded = model(candidate)
    segment = SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KLAL"])
    result = loaded.predict_segment(segment, issue_at=NOW, valid_at=NOW, features=FakeFeatures())
    assert result is not None and result.p_below_limits == pytest.approx(0.2)


@pytest.mark.parametrize("contributions", [RuntimeError("secret"), [[float("nan")]], [[1.0]]])
def test_attribution_failure_has_unknown_driver(candidate: Path, contributions: Any) -> None:
    result = predict(model(candidate, contributions=contributions))
    assert result is not None and result.cause == "unknown"


def test_driver_is_positive_model_attribution_not_factual_weather(candidate: Path) -> None:
    contributions = np.zeros((1, len(FEATURE_NAMES) + 1))
    visibility = next(i for i, name in enumerate(FEATURE_NAMES) if "visib" in name)
    contributions[0, visibility] = 2
    result = predict(model(candidate, contributions=contributions))
    assert result is not None and result.cause == "low_visibility"
    assert result.fact.values["strongest_model_driver"] == "low_visibility"
    assert "storm" not in result.fact.text


def test_logs_do_not_echo_model_or_exception_content(
    candidate: Path, caplog: pytest.LogCaptureFixture
) -> None:
    predict(model(candidate, value=RuntimeError("secret-user-text")))
    assert "RuntimeError" in caplog.text and "secret-user-text" not in caplog.text


def test_constructor_requires_explicit_candidate_opt_in(candidate: Path) -> None:
    loaded = load_weather_model(candidate, allow_unreleased=True)
    assert loaded is not None
    with pytest.raises(ValueError, match="research"):
        WeatherModel(loaded._booster, loaded.metadata)


@pytest.mark.parametrize("probability", [0, 0.00000001, 0.2, 0.5, 0.9, 1])
def test_identity_calibration_preserves_raw_probability_exactly(probability: float) -> None:
    assert calibrated_probability(probability, 1, 0) == probability


@pytest.mark.parametrize(
    ("probability", "slope", "intercept", "expected"),
    [(0.2, 2, 0, 1 / 17), (0.2, 0.5, 0, 1 / 3), (0.5, 1, math.log(3), 0.75), (0.8, 2, 0, 16 / 17)],
)
def test_known_logit_calibration_transform(
    probability: float,
    slope: float,
    intercept: float,
    expected: float,
) -> None:
    assert calibrated_probability(probability, slope, intercept) == pytest.approx(expected)


@pytest.mark.parametrize("probability", [0, 0.1, 0.5, 0.9, 1])
def test_zero_slope_returns_the_fitted_prior(probability: float) -> None:
    assert calibrated_probability(probability, 0, math.log(3)) == pytest.approx(0.75)


@pytest.mark.parametrize("probability", [0, 1])
@pytest.mark.parametrize("slope,intercept", [(2, 1), (1e308, 1e308), (1, -1e308)])
def test_nonidentity_calibration_boundaries_and_extremes_are_stable(
    probability: float,
    slope: float,
    intercept: float,
) -> None:
    calibrated = calibrated_probability(probability, slope, intercept)
    assert math.isfinite(calibrated) and 0 <= calibrated <= 1


def test_nonidentity_clipping_uses_shared_training_epsilon() -> None:
    assert calibrated_probability(0, 1, 1) == calibrated_probability(CALIBRATION_EPSILON, 1, 1)
    assert calibrated_probability(1, 1, 1) == calibrated_probability(1 - CALIBRATION_EPSILON, 1, 1)


@pytest.mark.parametrize(
    "arguments",
    [
        (math.nan, 1, 0),
        (math.inf, 1, 0),
        (-0.1, 1, 0),
        (1.1, 1, 0),
        (0.5, -1, 0),
        (0.5, math.nan, 0),
        (0.5, math.inf, 0),
        (0.5, 1, math.nan),
        (0.5, 1, math.inf),
        (0.5, 1, -math.inf),
        (True, 1, 0),
        (0.5, True, 0),
        (0.5, 1, False),
    ],
)
def test_invalid_calibration_input_is_rejected(arguments: tuple[float, float, float]) -> None:
    with pytest.raises(ValueError):
        calibrated_probability(*arguments)


@pytest.mark.parametrize("field", ["calibration_slope", "calibration_intercept"])
@pytest.mark.parametrize("invalid", [math.nan, math.inf, -math.inf, True, "1"])
def test_metadata_rejects_invalid_calibration_parameters(
    candidate: Path, field: str, invalid: Any
) -> None:
    with pytest.raises(ValueError):
        write_metadata(candidate, **{field: invalid})


def test_metadata_rejects_negative_calibration_slope(candidate: Path) -> None:
    with pytest.raises(ValueError):
        write_metadata(candidate, calibration_slope=-1)


def test_station_inference_calibrates_before_fact_and_segment_aggregation(candidate: Path) -> None:
    write_metadata(candidate, calibration_slope=0.5, calibration_intercept=0)
    loaded = model(candidate, value=0.2)
    station = predict(loaded)
    assert station is not None
    assert station.p_below_limits == pytest.approx(1 / 3)
    assert station.fact.values["p_below_limits"] == station.p_below_limits
    assert station.fact.values["calibration_slope"] == 0.5
    segment = loaded.predict_segment(
        SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KGIF"]),
        issue_at=NOW,
        valid_at=NOW + timedelta(minutes=40),
        features=FakeFeatures(),
    )
    assert segment is not None and segment.p_below_limits == pytest.approx(2 / 3)


def test_changed_calibration_invalidates_approved_release_evidence(candidate: Path) -> None:
    approve(candidate)
    assert load_weather_model(candidate) is not None
    write_metadata(candidate, calibration_slope=0.5)
    assert load_weather_model(candidate) is None
    approve(candidate)
    assert load_weather_model(candidate) is not None


@pytest.mark.parametrize(
    "calibration", [None, {}, {"slope": True, "intercept": 0}, {"slope": 1, "intercept": math.inf}]
)
def test_release_report_calibration_is_explicit_and_finite(
    candidate: Path, calibration: Any
) -> None:
    approve(candidate)
    evidence = json.loads((candidate / "evaluation.json").read_bytes())
    evidence["calibration"] = calibration
    raw = json.dumps(evidence).encode()
    (candidate / "evaluation.json").write_bytes(raw)
    write_metadata(candidate, evaluation_sha256=hashlib.sha256(raw).hexdigest())
    assert load_weather_model(candidate) is None
