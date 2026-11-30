"""Audit a saved forecast's misses; never fit, tune, approve or change an artifact."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from models.weather.dataset import ForecastExample, build_dataset, cohort_hash, load_history
from models.weather.metrics import binary_metrics
from models.weather.train import EVALUATION_LEADS, TrainingConfig, _matrix, temporal_split
from skycheck.clock import SystemClock
from skycheck.core import thresholds as th
from skycheck.ml.weather_guidance import GuidanceIndex, GuidedFeatureBuilder, load_guidance
from skycheck.ml.weather_model import (
    _MAX_EVALUATION_BYTES,
    _read_file,
    calibrated_probability,
    load_weather_model,
)


def miss_diagnostics(
    rows: Sequence[ForecastExample], probabilities: Sequence[float]
) -> dict[str, Any]:
    """Count paired disagreements and onset/continuation skill on future rows only."""
    if len(rows) != len(probabilities):
        raise ValueError("row and prediction lengths differ")
    binary_metrics([row.label for row in rows], probabilities, threshold=th.P_BELOW_YELLOW.value)
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    for row, probability in zip(rows, probabilities, strict=True):
        if row.lead_minutes <= 0:
            continue
        warning = probability > th.P_BELOW_YELLOW.value
        persistence = bool(row.persistence)
        transition = "already_dangerous" if persistence else "currently_not_dangerous"
        for key in (
            "future_overall",
            f"lead:{row.lead_minutes}",
            f"cause:{row.cause}",
            f"transition:{transition}",
            f"lead:{row.lead_minutes}:cause:{row.cause}",
            f"lead:{row.lead_minutes}:station:{row.station}",
        ):
            counts = groups[key]
            counts["rows"] += 1
            if row.label:
                counts["dangerous"] += 1
                counts["model_caught"] += warning
                counts["persistence_caught"] += persistence
                counts["current_danger_or_model_caught"] += warning or persistence
                outcome = (
                    "caught_both"
                    if warning and persistence
                    else "model_only"
                    if warning
                    else "persistence_only"
                    if persistence
                    else "missed_both"
                )
                counts[outcome] += 1
            else:
                counts["safe"] += 1
                counts["model_false_alarm"] += warning
                counts["persistence_false_alarm"] += persistence
                counts["current_danger_or_model_false_alarm"] += warning or persistence
    report: dict[str, Any] = {}
    for key, counts in sorted(groups.items()):
        report[key] = {
            **dict(counts),
            "model_recall": counts["model_caught"] / counts["dangerous"]
            if counts["dangerous"]
            else None,
            "persistence_recall": counts["persistence_caught"] / counts["dangerous"]
            if counts["dangerous"]
            else None,
            "model_false_alarm_rate": counts["model_false_alarm"] / counts["safe"]
            if counts["safe"]
            else None,
        }
    return report


def verify_forecast_metrics(
    rows: Sequence[ForecastExample], probabilities: Sequence[float], saved: dict[str, Any]
) -> None:
    """Both sides of paired comparisons must reproduce the sealed evaluation."""
    future = [(row, p) for row, p in zip(rows, probabilities, strict=True) if row.lead_minutes > 0]
    labels = [row.label for row, _ in future]
    for name, values in (
        ("model", [p for _, p in future]),
        ("persistence", [row.persistence for row, _ in future]),
    ):
        if binary_metrics(labels, values, threshold=th.P_BELOW_YELLOW.value) != saved[name]:
            raise ValueError(f"diagnostic {name} does not reproduce the sealed metrics")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--guidance", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    model = load_weather_model(args.artifact, allow_unreleased=True)
    if model is None:
        raise ValueError("invalid native artifact")
    meta = model.metadata
    raw = _read_file(
        args.artifact.resolve(strict=True), meta.evaluation_file, _MAX_EVALUATION_BYTES
    )
    if hashlib.sha256(raw).hexdigest() != meta.evaluation_sha256:
        raise ValueError("saved report hash mismatch")
    saved = json.loads(raw)
    history, guidance = load_history(args.csv), load_guidance(args.guidance)
    if history.input_sha256 != meta.data_sha256 or guidance.input_sha256 != meta.guidance_sha256:
        raise ValueError("source archive hash mismatch")
    # More warm-up than all feature lookbacks + age bounds. Verify the full
    # sealed test cohort afterwards; this is an optimization, not resampling.
    start = meta.validation_end - timedelta(days=1)
    history = replace(
        history, observations=tuple(row for row in history.observations if row.observed_at >= start)
    )
    features = GuidedFeatureBuilder(
        history.observations, GuidanceIndex(row for row in guidance.records if row.runtime >= start)
    )
    config = TrainingConfig(
        train_start=meta.train_start,
        train_end=meta.train_end,
        validation_end=meta.validation_end,
        test_end=meta.test_end,
        excluded_demo_day=None,
        sample_minutes=saved["split"].get("sample_minutes", 60),
    )
    dataset = build_dataset(
        history, EVALUATION_LEADS, config.sample_minutes, feature_builder=features
    )
    rows = temporal_split(dataset.examples, config).test
    if cohort_hash(rows) != saved["cohort_sha256"]:
        raise ValueError("diagnostic cohort differs from sealed scored cohort")
    probabilities = [
        calibrated_probability(float(p), meta.calibration_slope, meta.calibration_intercept)
        for p in model._booster.predict(_matrix(rows, dataset.feature_names))
    ]
    verify_forecast_metrics(rows, probabilities, saved["test"]["forecast_only"])
    report = {
        "evaluated_at": SystemClock().now().isoformat(),
        "model_sha256": meta.model_sha256,
        "data_sha256": meta.data_sha256,
        "guidance_sha256": meta.guidance_sha256,
        "cohort_sha256": saved["cohort_sha256"],
        "exploratory_diagnosis_only": True,
        "groups": miss_diagnostics(rows, probabilities),
        "limitations": [
            "Causes are mutually exclusive priority labels: storm, then visibility, then ceiling.",
            "Current-danger OR model is a station proxy, not end-to-end route validation.",
            "No thresholds, parameters or release flags are changed by this diagnostic.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                key: report["groups"].get(key)
                for key in (
                    "future_overall",
                    "lead:60",
                    "cause:thunderstorm",
                    "cause:low_visibility",
                    "cause:low_ceiling",
                    "transition:currently_not_dangerous",
                    "transition:already_dangerous",
                )
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
