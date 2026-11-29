"""Validated native XGBoost artifacts and fail-closed weather inference.

No training or archive imports belong here. Training and inference share the
feature builder, exact feature order and version. Unreleased candidates are
research-only; the default loader requires a hash-bound passing evaluation.
Returned probabilities are evidence for the rules, never colors or actions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from numbers import Real
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from skycheck.contracts import Fact, SegmentInfo
from skycheck.core import thresholds as th
from skycheck.hashing import sha256_of

if TYPE_CHECKING:
    import xgboost as xgb

    from skycheck.ml.weather_features import FeatureBuilder

log = logging.getLogger("skycheck.ml.weather")
_MAX_MODEL_BYTES = 64 * 1024 * 1024
_MAX_METADATA_BYTES = 1024 * 1024
_MAX_EVALUATION_BYTES = 16 * 1024 * 1024
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_STATION = re.compile(r"[A-Z][A-Z0-9]{3}\Z")
Driver = Literal["low_visibility", "low_ceiling", "thunderstorm", "unknown"]
CALIBRATION_EPSILON = 0.000001


def _finite_real(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("calibration values must be finite real numbers")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("calibration values must be finite real numbers") from None
    if not math.isfinite(number):
        raise ValueError("calibration values must be finite real numbers")
    return number


def calibrated_probability(probability: float, slope: float = 1.0, intercept: float = 0.0) -> float:
    """Apply a validation-fitted monotone logit calibration without changing identity.

    Training must use this same ``CALIBRATION_EPSILON`` when fitting logit scores.
    Clipping only applies to nonidentity transforms. Slope zero expresses the
    fitted prior; stable sigmoid branches handle extreme finite coefficients.
    """
    probability, slope, intercept = map(_finite_real, (probability, slope, intercept))
    if not 0 <= probability <= 1 or slope < 0:
        raise ValueError("calibration needs probability in [0, 1] and nonnegative slope")
    if slope == 1.0 and intercept == 0.0:
        return probability
    clipped = min(max(probability, CALIBRATION_EPSILON), 1 - CALIBRATION_EPSILON)
    logit = math.log(clipped) - math.log1p(-clipped)
    score = slope * logit + intercept
    if score >= 0:
        return 1 / (1 + math.exp(-score))
    exponential = math.exp(score)
    return exponential / (1 + exponential)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("weather model timestamps must be timezone-aware")
    return value.astimezone(UTC)


class WeatherModelMetadata(BaseModel):
    """Reproducibility and release evidence accompanying one native model file."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["weather-model.v1"] = "weather-model.v1"
    model_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    model_file: str
    model_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    feature_version: str
    feature_names: tuple[str, ...] = Field(min_length=1)
    data_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    guidance_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    data_kind: Literal["real_iem", "synthetic"]
    train_start: datetime
    train_end: datetime
    validation_end: datetime
    test_end: datetime
    created_at: datetime
    seed: int = Field(ge=0)
    xgboost_version: str = Field(min_length=1)
    release_approved: StrictBool = False
    evaluation_file: str = "evaluation.json"
    evaluation_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    operating_threshold: float = th.P_BELOW_YELLOW.value
    calibration_slope: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    calibration_intercept: float = Field(default=0.0, allow_inf_nan=False)
    min_lead_minutes: int = Field(default=0, ge=0)
    max_lead_minutes: int = Field(default=180, ge=1, le=180)
    training_leads_minutes: tuple[int, ...] = (0, 60, 120, 180)

    @field_validator("calibration_slope", "calibration_intercept", mode="before")
    @classmethod
    def _finite_calibration(cls, value: object) -> float:
        return _finite_real(value)

    @field_validator("model_file", "evaluation_file")
    @classmethod
    def _file_is_basename(cls, value: str) -> str:
        if not _BASENAME.fullmatch(value) or value in {".", ".."}:
            raise ValueError("artifact file must be a safe basename")
        return value

    @field_validator("train_start", "train_end", "validation_end", "test_end", "created_at")
    @classmethod
    def _aware_utc(cls, value: datetime) -> datetime:
        return _utc(value)

    @model_validator(mode="after")
    def _consistent(self) -> WeatherModelMetadata:
        if Path(self.model_file).suffix not in {".json", ".ubj"}:
            raise ValueError("only native JSON/UBJSON model artifacts are supported")
        if Path(self.evaluation_file).suffix != ".json":
            raise ValueError("evaluation evidence must be JSON")
        if len(set(self.feature_names)) != len(self.feature_names) or any(
            not name or len(name) > 128 for name in self.feature_names
        ):
            raise ValueError("feature names must be nonempty and unique")
        if not self.train_start < self.train_end < self.validation_end < self.test_end:
            raise ValueError("training, validation and test ranges must be chronological")
        if self.min_lead_minutes >= self.max_lead_minutes:
            raise ValueError("forecast lead domain is empty")
        if (
            not self.training_leads_minutes
            or len(set(self.training_leads_minutes)) != len(self.training_leads_minutes)
            or min(self.training_leads_minutes) != self.min_lead_minutes
            or max(self.training_leads_minutes) != self.max_lead_minutes
        ):
            raise ValueError("training leads must span the declared prediction domain")
        if any(
            isinstance(lead, bool) or not self.min_lead_minutes <= lead <= self.max_lead_minutes
            for lead in self.training_leads_minutes
        ):
            raise ValueError("training lead is outside the declared domain")
        if not math.isfinite(self.operating_threshold) or (
            self.operating_threshold != th.P_BELOW_YELLOW.value
        ):
            raise ValueError("operating threshold must match the deployed caution rule")
        return self


@dataclass(frozen=True)
class WeatherPrediction:
    p_below_limits: float
    cause: Driver
    fact: Fact
    station_probabilities: tuple[tuple[str, float], ...]


def _read_file(directory: Path, filename: str, maximum: int) -> bytes:
    if not _BASENAME.fullmatch(filename) or filename in {".", ".."}:
        raise ValueError("unsafe artifact basename")
    target = (directory / filename).resolve(strict=True)
    if target.parent != directory or not target.is_file() or target.stat().st_size > maximum:
        raise ValueError("artifact path or size is invalid")
    return target.read_bytes()


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _release_evidence(directory: Path, metadata: WeatherModelMetadata) -> bool:
    if not metadata.release_approved or metadata.data_kind != "real_iem":
        return False
    if metadata.evaluation_sha256 is None:
        return False
    raw = _read_file(directory, metadata.evaluation_file, _MAX_EVALUATION_BYTES)
    if _digest(raw) != metadata.evaluation_sha256:
        return False
    evidence = json.loads(raw)
    if not isinstance(evidence, dict):
        return False
    gate = evidence.get("release_gate")
    calibration = evidence.get("calibration")
    if not isinstance(calibration, dict):
        return False
    slope = _finite_real(calibration.get("slope"))
    intercept = _finite_real(calibration.get("intercept"))
    return (
        isinstance(gate, dict)
        and gate.get("approved") is True
        and (
            metadata.guidance_sha256 is None
            or (
                gate.get("requires_guidance_available") is True
                and isinstance(gate.get("matched_ablation_model_sha256"), str)
                and isinstance(gate.get("matched_ablation_cohort_sha256"), str)
            )
        )
        and evidence.get("model_sha256") == metadata.model_sha256
        and evidence.get("data_sha256") == metadata.data_sha256
        and evidence.get("feature_version") == metadata.feature_version
        and evidence.get("guidance_sha256") == metadata.guidance_sha256
        and slope == metadata.calibration_slope
        and intercept == metadata.calibration_intercept
    )


def load_weather_model(
    directory: str | Path, *, allow_unreleased: bool = False
) -> WeatherModel | None:
    """Load a native artifact or return unavailable; never unpickle model input.

    ``allow_unreleased`` is an explicit research/test facility. Production callers
    must leave it false. The hashes verify file consistency, not an author signature;
    deployments must source the bundle from their controlled artifact store.
    """
    try:
        import xgboost as xgb

        from skycheck.ml.weather_features import FEATURE_NAMES, FEATURE_VERSION
        from skycheck.ml.weather_guidance import GUIDANCE_FEATURE_NAMES, GUIDANCE_FEATURE_VERSION

        root = Path(directory).resolve(strict=True)
        metadata = WeatherModelMetadata.model_validate_json(
            _read_file(root, "metadata.json", _MAX_METADATA_BYTES)
        )
        expected_features = {
            FEATURE_VERSION: FEATURE_NAMES,
            GUIDANCE_FEATURE_VERSION: GUIDANCE_FEATURE_NAMES,
        }.get(metadata.feature_version)
        if (
            expected_features is None
            or metadata.feature_names != tuple(expected_features)
            or metadata.xgboost_version != xgb.__version__
        ):
            raise ValueError("artifact feature/runtime version mismatch")
        if (metadata.feature_version == GUIDANCE_FEATURE_VERSION) != (
            metadata.guidance_sha256 is not None
        ):
            raise ValueError("guidance feature version requires its archive provenance")
        if not allow_unreleased and not _release_evidence(root, metadata):
            raise ValueError("artifact has no approved real-data release evaluation")
        raw_model = _read_file(root, metadata.model_file, _MAX_MODEL_BYTES)
        if _digest(raw_model) != metadata.model_sha256:
            raise ValueError("model checksum mismatch")
        booster = xgb.Booster(params={"nthread": 1})
        booster.load_model(bytearray(raw_model))
        configuration = json.loads(booster.save_config())
        if configuration["learner"]["objective"]["name"] != "binary:logistic":
            raise ValueError("weather model must predict a binary probability")
        if booster.num_features() != len(expected_features) or booster.feature_names != list(
            expected_features
        ):
            raise ValueError("model feature order mismatch")
        return WeatherModel(booster, metadata, allow_unreleased=allow_unreleased)
    except Exception as error:  # a broken artifact must mean NO_PREDICTION, never green
        log.warning("weather.model_unavailable error=%s", type(error).__name__)
        return None


class WeatherModel:
    """One loaded model; deterministic shared feature transformation at any ETA."""

    def __init__(
        self,
        booster: xgb.Booster,
        metadata: WeatherModelMetadata,
        *,
        allow_unreleased: bool = False,
    ) -> None:
        if not allow_unreleased and (
            not metadata.release_approved or metadata.data_kind != "real_iem"
        ):
            raise ValueError("candidate artifacts require an explicit research opt-in")
        self._booster = booster
        self.metadata = metadata

    def _driver(self, matrix: Any) -> Driver:
        try:
            import numpy as np

            contributions = np.asarray(self._booster.predict(matrix, pred_contribs=True))
            if contributions.shape != (1, len(self.metadata.feature_names) + 1):
                return "unknown"
            if not np.isfinite(contributions).all():
                return "unknown"
            grouped: dict[Driver, float] = {
                "low_visibility": 0.0,
                "low_ceiling": 0.0,
                "thunderstorm": 0.0,
                "unknown": 0.0,
            }
            for name, value in zip(self.metadata.feature_names, contributions[0, :-1], strict=True):
                positive = max(0.0, float(value))
                if "visib" in name:
                    grouped["low_visibility"] += positive
                elif "ceil" in name:
                    grouped["low_ceiling"] += positive
                elif any(part in name for part in ("ts", "thunder", "cb", "tcu")):
                    grouped["thunderstorm"] += positive
                else:
                    grouped["unknown"] += positive
            driver = max(grouped, key=lambda key: grouped[key])
            return driver if grouped[driver] > 0 else "unknown"
        except Exception:
            return "unknown"  # attribution failure never invents a weather cause

    def _fact(
        self,
        *,
        subject: str,
        values: dict[str, float | str],
        probability: float,
        issue_at: datetime,
        valid_at: datetime,
        lead: float,
        cause: Driver,
        upper_bound: bool,
    ) -> Fact:
        wording = (
            "below-limits probability upper bound" if upper_bound else "below-limits probability"
        )
        fact = Fact(
            id="",
            kind="prediction",
            text=f"{subject} {wording} is {probability!r} at {valid_at:%H:%M} UTC.",
            values={
                **values,
                "p_below_limits": probability,
                "lead_minutes": lead,
                "issued_at_utc": issue_at.isoformat(),
                "valid_at_utc": valid_at.isoformat(),
                "strongest_model_driver": cause,
                "model_version": self.metadata.model_version,
                "model_sha256": self.metadata.model_sha256,
                "data_sha256": self.metadata.data_sha256,
                **(
                    {"guidance_sha256": self.metadata.guidance_sha256}
                    if self.metadata.guidance_sha256 is not None
                    else {}
                ),
                "feature_version": self.metadata.feature_version,
                "calibration_slope": self.metadata.calibration_slope,
                "calibration_intercept": self.metadata.calibration_intercept,
                "aggregation": "union_bound" if upper_bound else "station",
            },
            source=f"SkyCheck weather model {self.metadata.model_version}",
            observed_at=issue_at,
            sim=self.metadata.data_kind == "synthetic",
        )
        return fact.model_copy(update={"id": f"F-PREDICTION-{sha256_of(fact)}"})

    def predict_station(
        self,
        station: str,
        *,
        issue_at: datetime,
        valid_at: datetime,
        features: FeatureBuilder,
    ) -> WeatherPrediction | None:
        """Predict at the actual requested ETA, including intermediate 40-minute leads."""
        try:
            import numpy as np
            import xgboost as xgb

            from skycheck.ml.weather_features import STATIONS

            if not _STATION.fullmatch(station) or station not in STATIONS:
                return None
            issue_at, valid_at = _utc(issue_at), _utc(valid_at)
            if issue_at < self.metadata.validation_end:
                return None  # weights/calibration/selection must predate the forecast issue
            lead = (valid_at - issue_at).total_seconds() / 60
            if not self.metadata.min_lead_minutes <= lead <= self.metadata.max_lead_minutes:
                return None
            vector = features.build(station, issue_at, lead)
            if vector is None or tuple(features.feature_names) != self.metadata.feature_names:
                return None
            if (
                vector.station != station
                or _utc(vector.issue_at) != issue_at
                or _utc(vector.valid_at) != valid_at
                or not math.isclose(vector.lead_minutes, lead, abs_tol=1e-9, rel_tol=0)
            ):
                return None
            observed_at = _utc(vector.observed_at)
            if not 0 <= (issue_at - observed_at).total_seconds() <= th.METAR_MAX_AGE.value * 60:
                return None
            if not vector.source_times or any(_utc(at) > issue_at for at in vector.source_times):
                return None
            values = np.asarray([vector.values], dtype=np.float32)
            if values.shape != (1, len(self.metadata.feature_names)) or np.isinf(values).any():
                return None
            lead_value = float(values[0, self.metadata.feature_names.index("lead_minutes")])
            if not math.isclose(lead_value, lead, abs_tol=0.00001, rel_tol=0):
                return None

            def field(name: str) -> float:
                return float(values[0, self.metadata.feature_names.index(name)])

            visibility, ceiling = field("visibility_mi"), field("ceiling_ft")
            clear, age_minutes = field("sky_clear"), field("observation_age_minutes")
            if not math.isfinite(visibility) or visibility < 0 or clear not in {0, 1}:
                return None
            less, greater = field("visibility_less_than"), field("visibility_greater_than")
            if less not in {0, 1} or greater not in {0, 1} or less + greater > 1:
                return None
            if (less and visibility > th.VIS_MIN.value) or (
                greater and visibility < th.VIS_MIN.value
            ):
                return None
            if clear == 0 and (not math.isfinite(ceiling) or ceiling < 0):
                return None
            if clear == 1 and not math.isnan(ceiling):
                return None
            if not math.isfinite(age_minutes) or not 0 <= age_minutes <= th.METAR_MAX_AGE.value:
                return None
            if not math.isclose(
                age_minutes,
                (issue_at - observed_at).total_seconds() / 60,
                abs_tol=0.0001,
                rel_tol=0,
            ):
                return None
            for known_station in STATIONS:
                if field(f"station_{known_station}") != float(known_station == station):
                    return None
            if any(field(name) not in {0, 1} for name in ("ts", "vcts", "cb_tcu")):
                return None
            if self.metadata.guidance_sha256 is not None:
                from skycheck.ml.weather_guidance import (
                    ASSUMED_AVAILABILITY_MINUTES,
                    MAX_CYCLE_AGE_MINUTES,
                )

                available = field("guidance_available")
                if available != 1:
                    # The observation-only fallback has not been qualified.
                    return None
                if (
                    not ASSUMED_AVAILABILITY_MINUTES
                    <= field("guidance_age_minutes")
                    <= (MAX_CYCLE_AGE_MINUTES)
                ):
                    return None
                for side in ("lower", "upper"):
                    offset = field(f"guidance_{side}_offset_minutes")
                    if not math.isfinite(offset) or not 0 <= offset <= 60:
                        return None
                    for kind, maximum in (("cig_category", 8), ("vis_category", 7)):
                        value = field(f"guidance_{side}_{kind}")
                        if not math.isnan(value) and (
                            not math.isfinite(value)
                            or value != int(value)
                            or not 1 <= value <= maximum
                        ):
                            return None
                    for kind in ("lightning_probability", "convection_probability"):
                        value = field(f"guidance_{side}_{kind}")
                        if not math.isnan(value) and not 0 <= value <= 1:
                            return None
            # NaN is the declared representation of unavailable OPTIONAL features.
            matrix = xgb.DMatrix(
                values, feature_names=list(self.metadata.feature_names), missing=np.nan
            )
            output = np.asarray(self._booster.predict(matrix))
            if output.shape != (1,):
                return None
            probability = float(output[0])
            if not math.isfinite(probability) or not 0 <= probability <= 1:
                return None
            probability = calibrated_probability(
                probability, self.metadata.calibration_slope, self.metadata.calibration_intercept
            )
            cause = self._driver(matrix)
            fact = self._fact(
                subject=station,
                values={"station_icao": station},
                probability=probability,
                issue_at=issue_at,
                valid_at=valid_at,
                lead=lead,
                cause=cause,
                upper_bound=False,
            )
            return WeatherPrediction(probability, cause, fact, ((station, probability),))
        except Exception as error:
            log.warning("weather.prediction_unavailable error=%s", type(error).__name__)
            return None

    def predict_segment(
        self,
        segment: SegmentInfo,
        *,
        issue_at: datetime,
        valid_at: datetime,
        features: FeatureBuilder,
    ) -> WeatherPrediction | None:
        """All assigned stations are required; combine by a conservative union bound.

        ``min(1, sum(p_station))`` needs no station-independence assumption. It is
        an upper-bound aggregation of model estimates, not a calibrated segment
        event probability or a guarantee that station probabilities are calibrated.
        """
        try:
            segment = SegmentInfo.model_validate_json(segment.model_dump_json())
            if not re.fullmatch(r"[A-Z0-9]{3,4}-[A-Z0-9]{3,4}", segment.segment_id):
                return None
            if segment.segment_id.split("-") != sorted(segment.segment_id.split("-")):
                return None
            stations = sorted(set(segment.stations))
            if not stations:
                return None
            predictions: list[WeatherPrediction] = []
            for station in stations:
                prediction = self.predict_station(
                    station,
                    issue_at=issue_at,
                    valid_at=valid_at,
                    features=features,
                )
                if prediction is None:
                    return None
                predictions.append(prediction)
            probability = min(1.0, math.fsum(p.p_below_limits for p in predictions))
            cause = max(predictions, key=lambda p: p.p_below_limits).cause
            issued, valid = _utc(issue_at), _utc(valid_at)
            fact = self._fact(
                subject=f"Segment {segment.segment_id}",
                values={"segment_id": segment.segment_id},
                probability=probability,
                issue_at=issued,
                valid_at=valid,
                lead=(valid - issued).total_seconds() / 60,
                cause=cause,
                upper_bound=True,
            )
            probabilities = tuple(
                pair for prediction in predictions for pair in prediction.station_probabilities
            )
            return WeatherPrediction(probability, cause, fact, probabilities)
        except Exception as error:
            log.warning("weather.segment_prediction_unavailable error=%s", type(error).__name__)
            return None
