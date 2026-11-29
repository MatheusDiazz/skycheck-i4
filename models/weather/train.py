"""Reproducible M5 training with purged chronological validation and a release gate.

Run from the repository root with ``uv run --project services/api python -m
models.weather.train --help``. Raw data and native artifacts remain git-ignored;
the dated evaluation report is suitable for the Accuracy tab and code review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import xgboost as xgb
from sklearn.linear_model import LogisticRegression

from models.weather.dataset import ForecastExample, build_dataset, load_history
from models.weather.metrics import binary_metrics
from skycheck.clock import Clock, SystemClock
from skycheck.core import thresholds as th
from skycheck.ml.weather_features import FEATURE_VERSION
from skycheck.ml.weather_guidance import (
    GUIDANCE_FEATURE_VERSION,
    GuidanceHistory,
    GuidanceIndex,
    GuidedFeatureBuilder,
    load_guidance,
)
from skycheck.ml.weather_model import (
    CALIBRATION_EPSILON,
    WeatherModelMetadata,
    calibrated_probability,
)

TRAINING_LEADS = (0, 60, 120, 180)
EVALUATION_LEADS = (0, 40, 60, 120, 180)


@dataclass(frozen=True)
class Candidate:
    max_depth: int = 3
    rounds: int = 80
    learning_rate: float = 0.08
    positive_weight: float = 1.0


@dataclass(frozen=True)
class TrainingConfig:
    train_start: datetime = datetime(2024, 11, 1, tzinfo=UTC)
    train_end: datetime = datetime(2025, 11, 1, tzinfo=UTC)
    validation_end: datetime = datetime(2026, 5, 1, tzinfo=UTC)
    test_end: datetime = datetime(2026, 11, 1, tzinfo=UTC)
    seed: int = 2026
    threads: int = 2
    sample_minutes: int = 60
    data_kind: Literal["real_iem", "synthetic"] = "real_iem"
    model_version: str = "weather-v1"
    # Predeclared prototype release policy, not an aviation operating limit.
    max_false_alarm_rate: float = 0.25
    excluded_demo_day: date | None = date(2026, 6, 18)
    candidates: tuple[Candidate, ...] = field(
        default_factory=lambda: (
            Candidate(),
            Candidate(max_depth=4, rounds=100),
            Candidate(max_depth=3, rounds=100, positive_weight=3),
        )
    )


@dataclass(frozen=True)
class TemporalSplit:
    train: tuple[ForecastExample, ...]
    validation: tuple[ForecastExample, ...]
    test: tuple[ForecastExample, ...]
    excluded: dict[str, int]


def lead_minutes(row: ForecastExample) -> int:
    return int((row.valid_at - row.issue_at).total_seconds() / 60)


def temporal_split(rows: Sequence[ForecastExample], config: TrainingConfig) -> TemporalSplit:
    cutoffs = (config.train_start, config.train_end, config.validation_end, config.test_end)
    if any(at.tzinfo is None or at.utcoffset() is None for at in cutoffs):
        raise ValueError("split cutoffs must be timezone-aware")
    if not config.train_start < config.train_end < config.validation_end < config.test_end:
        raise ValueError("split cutoffs must increase strictly")
    groups: list[list[ForecastExample]] = [[], [], []]
    excluded: Counter[str] = Counter()
    for row in rows:
        if row.source_max_at > row.issue_at or row.target_observed_at > row.valid_at:
            raise ValueError("dataset contains future feature or target evidence")
        if row.valid_at < row.issue_at or lead_minutes(row) not in EVALUATION_LEADS:
            raise ValueError("dataset contains an unsupported target horizon")
        if not config.train_start <= row.issue_at < config.test_end:
            excluded["outside_requested_time_range"] += 1
            continue
        group = (
            0
            if row.issue_at < config.train_end
            else (1 if row.issue_at < config.validation_end else 2)
        )
        start, end = cutoffs[group], cutoffs[group + 1]
        if row.valid_at >= end or not start <= row.target_observed_at < end:
            excluded["target_crosses_split_boundary"] += 1
            continue
        if group < 2 and lead_minutes(row) not in TRAINING_LEADS:
            excluded["intermediate_horizon_reserved_for_test"] += 1
            continue
        if group == 2 and config.excluded_demo_day in (row.issue_at.date(), row.valid_at.date()):
            excluded["previously_selected_demo_day"] += 1
            continue
        groups[group].append(row)
    return TemporalSplit(tuple(groups[0]), tuple(groups[1]), tuple(groups[2]), dict(excluded))


def _matrix(rows: Sequence[ForecastExample], feature_names: Sequence[str]) -> xgb.DMatrix:
    values = np.asarray([row.features for row in rows], dtype=np.float32)
    if values.ndim != 2 or values.shape[1] != len(feature_names) or np.isinf(values).any():
        raise ValueError("feature matrix has invalid shape or infinite values")
    return xgb.DMatrix(
        values,
        label=np.asarray([row.label for row in rows]),
        feature_names=list(feature_names),
        missing=np.nan,
        nthread=2,
    )


def _require_classes(rows: Sequence[ForecastExample], label: str) -> None:
    if {row.label for row in rows} != {0, 1}:
        raise ValueError(f"{label} requires known safe and unsafe labels")


def _fit(
    rows: Sequence[ForecastExample],
    names: Sequence[str],
    candidate: Candidate,
    config: TrainingConfig,
) -> xgb.Booster:
    if candidate.rounds < 1 or candidate.max_depth < 1 or config.threads < 1:
        raise ValueError("training parameters must be positive")
    return xgb.train(
        {
            "objective": "binary:logistic",
            "eval_metric": "logloss",
            "tree_method": "hist",
            "max_depth": candidate.max_depth,
            "eta": candidate.learning_rate,
            "scale_pos_weight": candidate.positive_weight,
            "seed": config.seed,
            "nthread": config.threads,
            "subsample": 1,
            "colsample_bytree": 1,
        },
        _matrix(rows, names),
        num_boost_round=candidate.rounds,
    )


def _climatology(train: Sequence[ForecastExample], rows: Sequence[ForecastExample]) -> list[float]:
    grouped: dict[tuple[str, int], list[int]] = {}
    for row in train:
        grouped.setdefault((row.station, lead_minutes(row)), []).append(row.label)
    global_rate = sum(row.label for row in train) / len(train)
    by_station: dict[str, list[int]] = {}
    for row in train:
        by_station.setdefault(row.station, []).append(row.label)
    result: list[float] = []
    for row in rows:
        labels = grouped.get((row.station, lead_minutes(row)), by_station.get(row.station, []))
        result.append(sum(labels) / len(labels) if labels else global_rate)
    return result


def calibration_split(
    rows: Sequence[ForecastExample], config: TrainingConfig
) -> tuple[tuple[ForecastExample, ...], tuple[ForecastExample, ...], datetime]:
    boundary = config.train_end + (config.validation_end - config.train_end) / 2
    calibration = tuple(
        row
        for row in rows
        if lead_minutes(row) > 0 and row.valid_at < boundary and row.target_observed_at < boundary
    )
    selection = tuple(row for row in rows if lead_minutes(row) > 0 and row.issue_at >= boundary)
    _require_classes(calibration, "calibration")
    _require_classes(selection, "candidate selection")
    return calibration, selection, boundary


def fit_calibration(
    labels: Sequence[int], probabilities: Sequence[float], *, seed: int
) -> tuple[float, float]:
    values = np.asarray(probabilities, dtype=float)
    if len(labels) != len(values) or set(labels) != {0, 1} or not np.isfinite(values).all():
        raise ValueError("calibration needs finite predictions and both known classes")
    if ((values < 0) | (values > 1)).any():
        raise ValueError("calibration probabilities must be between zero and one")
    values = np.clip(values, CALIBRATION_EPSILON, 1 - CALIBRATION_EPSILON)
    logits = np.log(values / (1 - values)).reshape(-1, 1)
    calibration = LogisticRegression(random_state=seed).fit(logits, labels)
    slope, intercept = float(calibration.coef_[0, 0]), float(calibration.intercept_[0])
    if slope < 0:
        rate = sum(labels) / len(labels)
        return 0.0, float(np.log(rate / (1 - rate)))
    return slope, intercept


def holdout_coverage(
    coverage: dict[str, dict[str, int]], rows: Sequence[ForecastExample], config: TrainingConfig
) -> dict[str, Any]:
    grouped: dict[str, Counter[str]] = {}
    for key, counts in coverage.items():
        day, lead, station = key.split("|")
        issue_day = date.fromisoformat(day)
        if config.validation_end.date() <= issue_day < config.test_end.date() and (
            issue_day != config.excluded_demo_day
        ):
            for group in (f"lead:{lead}", f"station:{station}:lead:{lead}"):
                grouped.setdefault(group, Counter()).update(counts)
    for row in rows:
        for group in (
            f"lead:{lead_minutes(row)}",
            f"station:{row.station}:lead:{lead_minutes(row)}",
        ):
            grouped.setdefault(group, Counter())["scored_after_partition_filters"] += 1
    return {
        group: {
            **dict(counts),
            "scored_fraction_of_candidate_issues": counts["scored_after_partition_filters"]
            / counts["candidate_issues"]
            if counts["candidate_issues"]
            else None,
        }
        for group, counts in sorted(grouped.items())
    }


def _scores(
    rows: Sequence[ForecastExample], probabilities: Sequence[float], climatology: Sequence[float]
) -> dict[str, Any]:
    labels = [row.label for row in rows]
    return {
        name: binary_metrics(labels, values, threshold=th.P_BELOW_YELLOW.value)
        for name, values in (
            ("model", probabilities),
            ("persistence", [row.persistence for row in rows]),
            ("climatology", climatology),
        )
    }


def evaluate_predictions(
    rows: Sequence[ForecastExample],
    probabilities: Sequence[float],
    *,
    train: Sequence[ForecastExample],
) -> dict[str, Any]:
    if len(rows) != len(probabilities):
        raise ValueError("predictions and labels must have equal length")
    climate = _climatology(train, rows)
    report: dict[str, Any] = {"overall": _scores(rows, probabilities, climate)}
    for title, key in (
        ("by_lead_minutes", lambda r: str(lead_minutes(r))),
        ("by_station", lambda r: r.station),
        ("by_station_and_lead", lambda r: f"{r.station}:{lead_minutes(r)}"),
    ):
        groups = sorted({key(row) for row in rows})
        report[title] = {}
        for group in groups:
            indexes = [i for i, row in enumerate(rows) if key(row) == group]
            report[title][group] = _scores(
                [rows[i] for i in indexes],
                [probabilities[i] for i in indexes],
                [climate[i] for i in indexes],
            )
    forecast = [i for i, row in enumerate(rows) if lead_minutes(row) > 0]
    report["forecast_only"] = _scores(
        [rows[i] for i in forecast],
        [probabilities[i] for i in forecast],
        [climate[i] for i in forecast],
    )
    summer = [i for i, row in enumerate(rows) if 6 <= row.valid_at.month <= 9]
    report["summer"] = _scores(
        [rows[i] for i in summer], [probabilities[i] for i in summer], [climate[i] for i in summer]
    )
    summer_forecasts = [i for i in summer if lead_minutes(rows[i]) > 0]
    report["summer_forecast_only"] = _scores(
        [rows[i] for i in summer_forecasts],
        [probabilities[i] for i in summer_forecasts],
        [climate[i] for i in summer_forecasts],
    )
    return report


def release_gate(
    evaluation: dict[str, Any], *, data_kind: str, max_false_alarm_rate: float
) -> dict[str, Any]:
    """Fail closed on missing evidence and on a model that merely predicts red everywhere."""
    reasons: list[str] = []
    if data_kind != "real_iem":
        reasons.append("synthetic_or_unverified_training_data")
    forecast = evaluation["forecast_only"]
    model, baseline = forecast["model"]["metrics"], forecast["persistence"]["metrics"]
    if model["missed_danger_rate"] is None or baseline["missed_danger_rate"] is None:
        reasons.append("forecast_danger_examples_missing")
    elif model["missed_danger_rate"] >= baseline["missed_danger_rate"]:
        reasons.append("forecast_missed_danger_does_not_beat_persistence")
    if model["false_alarm_rate"] is None or model["false_alarm_rate"] > max_false_alarm_rate:
        reasons.append("forecast_false_alarm_cap_failed")
    climate_brier = forecast["climatology"]["metrics"]["brier_score"]
    if (
        model["brier_score"] is None
        or climate_brier is None
        or model["brier_score"] > climate_brier
    ):
        reasons.append("forecast_brier_does_not_beat_climatology")
    for lead in (40, 60, 120, 180):
        row = evaluation["by_lead_minutes"].get(str(lead))
        if row is None:
            reasons.append(f"missing_test_horizon_{lead}")
            continue
        current, persistence = row["model"]["metrics"], row["persistence"]["metrics"]
        if current["missed_danger_rate"] is None or persistence["missed_danger_rate"] is None:
            reasons.append(f"missing_danger_labels_at_{lead}")
        elif current["missed_danger_rate"] > persistence["missed_danger_rate"]:
            reasons.append(f"missed_danger_worse_than_persistence_at_{lead}")
        if (
            current["false_alarm_rate"] is None
            or current["false_alarm_rate"] > max_false_alarm_rate
        ):
            reasons.append(f"false_alarm_cap_failed_at_{lead}")
    summer = evaluation["summer_forecast_only"]["model"]["counts"]
    if not summer["positive"] or not summer["negative"]:
        reasons.append("summer_safe_or_danger_labels_missing")
    return {
        "approved": not reasons,
        "reasons": reasons,
        "policy_source": th.TEAM,
        "operating_threshold": th.P_BELOW_YELLOW.value,
        "comparison": "strict probability > operating threshold",
        "max_false_alarm_rate": max_false_alarm_rate,
        "zero_hour_note": (
            "Reported diagnostically; existing observed-weather rules remain authoritative."
        ),
    }


def train_pipeline(
    csv_path: Path,
    bundle_dir: Path,
    *,
    config: TrainingConfig,
    clock: Clock,
    guidance: GuidanceHistory | None = None,
) -> dict[str, Any]:
    print("Loading historical METARs", file=sys.stderr, flush=True)
    history = load_history(csv_path)
    dataset = build_dataset(
        history,
        leads_minutes=EVALUATION_LEADS,
        sample_minutes=config.sample_minutes,
        feature_builder=GuidedFeatureBuilder(history.observations, GuidanceIndex(guidance.records))
        if guidance is not None
        else None,
    )
    feature_version = GUIDANCE_FEATURE_VERSION if guidance is not None else FEATURE_VERSION
    split = temporal_split(dataset.examples, config)
    print(
        f"Split rows: train={len(split.train)} validation={len(split.validation)} "
        f"test={len(split.test)}",
        file=sys.stderr,
        flush=True,
    )
    for name, rows in (
        ("training", split.train),
        ("validation", split.validation),
        ("test", split.test),
    ):
        _require_classes(rows, name)
    if not 0 <= config.max_false_alarm_rate < 1 or not config.candidates:
        raise ValueError("release policy requires a false-alarm cap below one and candidates")
    calibration_rows, selection_rows, calibration_end = calibration_split(split.validation, config)
    calibration_matrix = _matrix(calibration_rows, dataset.feature_names)
    selection_matrix = _matrix(selection_rows, dataset.feature_names)
    validation_rows: list[dict[str, Any]] = []
    best: tuple[tuple[float, ...], xgb.Booster, Candidate, float, float] | None = None
    for candidate in config.candidates:
        print(f"Training fixed candidate {asdict(candidate)}", file=sys.stderr, flush=True)
        booster = _fit(split.train, dataset.feature_names, candidate, config)
        slope, intercept = fit_calibration(
            [row.label for row in calibration_rows],
            booster.predict(calibration_matrix).tolist(),
            seed=config.seed,
        )
        values = [
            calibrated_probability(float(p), slope, intercept)
            for p in booster.predict(selection_matrix)
        ]
        scores = binary_metrics(
            [row.label for row in selection_rows], values, threshold=th.P_BELOW_YELLOW.value
        )
        metrics = scores["metrics"]
        rank = (
            float(metrics["false_alarm_rate"] > config.max_false_alarm_rate),
            metrics["missed_danger_rate"],
            metrics["false_alarm_rate"],
            metrics["brier_score"],
        )
        validation_rows.append(
            {
                "parameters": asdict(candidate),
                "scores": scores,
                "calibration": {"slope": slope, "intercept": intercept},
            }
        )
        if best is None or rank < best[0]:
            best = (rank, booster, candidate, slope, intercept)
    assert best is not None
    _, booster, selected, slope, intercept = best
    # The test matrix is first constructed/evaluated AFTER validation selection.
    probabilities = [
        calibrated_probability(float(p), slope, intercept)
        for p in booster.predict(_matrix(split.test, dataset.feature_names))
    ]
    evaluation = evaluate_predictions(split.test, probabilities, train=split.train)
    evaluation["coverage_by_station_and_lead"] = holdout_coverage(
        dataset.coverage, split.test, config
    )
    gate = release_gate(
        evaluation, data_kind=config.data_kind, max_false_alarm_rate=config.max_false_alarm_rate
    )
    bundle_dir.mkdir(parents=True, exist_ok=True)
    model_file = f"{config.model_version}.json"
    if Path(model_file).name != model_file:
        raise ValueError("model version must be a safe basename")
    model_path = bundle_dir / model_file
    booster.save_model(model_path)
    model_sha = hashlib.sha256(model_path.read_bytes()).hexdigest()
    at = clock.now()
    report: dict[str, Any] = {
        "evaluation": "M5 weather forecasting",
        "suite_version": 1,
        "data_kind": config.data_kind,
        "evaluated_at": at.isoformat(),
        "test_date": at.date().isoformat(),
        "data_sha256": dataset.input_sha256,
        "model_sha256": model_sha,
        "feature_version": feature_version,
        "guidance_sha256": guidance.input_sha256 if guidance is not None else None,
        "guidance_quality": guidance.quality if guidance is not None else None,
        "model_version": config.model_version,
        "seed": config.seed,
        "calibration": {"slope": slope, "intercept": intercept},
        "versions": {"xgboost": xgb.__version__, "numpy": np.__version__},
        "quality": dataset.quality,
        "purged_examples": split.excluded,
        "split": {
            "train_start": config.train_start.isoformat(),
            "train_end": config.train_end.isoformat(),
            "validation_end": config.validation_end.isoformat(),
            "test_end": config.test_end.isoformat(),
            "train_size": len(split.train),
            "validation_size": len(split.validation),
            "calibration_end": calibration_end.isoformat(),
            "calibration_size": len(calibration_rows),
            "selection_size": len(selection_rows),
            "test_size": len(split.test),
            "sample_minutes": config.sample_minutes,
            "training_leads_minutes": TRAINING_LEADS,
            "test_leads_minutes": EVALUATION_LEADS,
            "excluded_demo_day": config.excluded_demo_day.isoformat()
            if config.excluded_demo_day
            else None,
        },
        "selected_candidate": asdict(selected),
        "validation_candidates": validation_rows,
        "test": evaluation,
        "release_gate": gate,
        "limitations": [
            "METAR observation timestamps approximate availability; receipt times are absent.",
            "Unknown targets are excluded, never labeled safe; coverage denominators are reported.",
            "No historical TAF evidence is available, so no TAF features are fabricated.",
            "Station forecast metrics are not a validation of segment union-bound aggregation.",
            "A temporal holdout does not establish operational aviation safety.",
            (
                "The 40-minute subset requires a newly observed target; "
                "its station coverage is selective."
            ),
            (
                "A provisional run was inspected during code validation; "
                "this is not a pristine blind holdout."
            ),
        ],
    }
    if guidance is not None:
        report["limitations"][-1] = (
            "The prior observation-only 2026 test was inspected; this distinct 2024 test "
            "was declared before scoring and is not used for selection or tuning."
        )
        available_index = dataset.feature_names.index("guidance_available")
        report["guidance_coverage"] = {
            group: {
                "rows": len(rows),
                "available": sum(row.features[available_index] == 1 for row in rows),
            }
            for group, rows in (
                ("train", split.train),
                ("validation", split.validation),
                ("test", split.test),
                *(
                    (station, tuple(row for row in split.test if row.station == station))
                    for station in sorted({row.station for row in split.test})
                ),
            )
        }
        report["limitations"].extend(
            [
                "LAMP runtime+90min availability is an assumption, not an audited receipt.",
                "IEM retains only 00/06/12/18 LAMP cycles and truncates nominal bulletin minutes.",
                "LAMP categorical ceiling/visibility are encodings, not direct feet/miles.",
            ]
        )
    report_text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    evaluation_path = bundle_dir / "evaluation.json"
    evaluation_path.write_text(report_text, encoding="utf-8")
    metadata = WeatherModelMetadata(
        model_version=config.model_version,
        model_file=model_file,
        model_sha256=model_sha,
        feature_names=dataset.feature_names,
        feature_version=feature_version,
        guidance_sha256=guidance.input_sha256 if guidance is not None else None,
        data_sha256=dataset.input_sha256,
        data_kind=config.data_kind,
        train_start=config.train_start,
        train_end=config.train_end,
        validation_end=config.validation_end,
        test_end=config.test_end,
        created_at=at,
        seed=config.seed,
        xgboost_version=xgb.__version__,
        release_approved=gate["approved"],
        evaluation_sha256=hashlib.sha256(evaluation_path.read_bytes()).hexdigest(),
        operating_threshold=th.P_BELOW_YELLOW.value,
        calibration_slope=slope,
        calibration_intercept=intercept,
    )
    (bundle_dir / "metadata.json").write_text(
        metadata.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--csv", type=Path, default=Path("data/raw/iem/asos_metar_20241101_20261101.csv")
    )
    parser.add_argument("--output", type=Path, default=Path("models/artifacts/weather-v1"))
    parser.add_argument("--report", type=Path, default=Path("evals/results/weather.json"))
    parser.add_argument("--data-kind", choices=("real_iem", "synthetic"), required=True)
    parser.add_argument("--sample-minutes", type=int, default=60)
    parser.add_argument("--guidance", type=Path, nargs="+")
    experiment = parser.add_mutually_exclusive_group()
    experiment.add_argument("--fresh-guidance-experiment", action="store_true")
    experiment.add_argument("--fresh-observation-ablation", action="store_true")
    args = parser.parse_args()
    config = TrainingConfig(data_kind=args.data_kind, sample_minutes=args.sample_minutes)
    if args.fresh_guidance_experiment or args.fresh_observation_ablation:
        if args.fresh_guidance_experiment and not args.guidance:
            parser.error("the declared fresh experiment requires archived guidance")
        if args.fresh_observation_ablation and args.guidance:
            parser.error("the matched observation-only ablation cannot use guidance")
        config = TrainingConfig(
            train_start=datetime(2022, 11, 1, tzinfo=UTC),
            train_end=datetime(2023, 11, 1, tzinfo=UTC),
            validation_end=datetime(2024, 5, 1, tzinfo=UTC),
            test_end=datetime(2024, 11, 1, tzinfo=UTC),
            excluded_demo_day=None,
            model_version="weather-lamp-v1"
            if args.fresh_guidance_experiment
            else "weather-observation-ablation-2024",
            data_kind=args.data_kind,
            sample_minutes=args.sample_minutes,
        )
    report = train_pipeline(
        args.csv,
        args.output,
        config=config,
        clock=SystemClock(),
        guidance=load_guidance(args.guidance) if args.guidance else None,
    )
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "report": str(args.report),
                "release_gate": report["release_gate"],
                "model": report["test"]["forecast_only"]["model"]["metrics"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
