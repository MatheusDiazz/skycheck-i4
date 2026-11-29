"""Re-evaluate the saved native candidate without fitting or selecting another model."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

from models.weather.dataset import build_dataset, cohort_hash, load_history
from models.weather.guidance_evaluation import guidance_evaluation, qualify_guidance
from models.weather.train import (
    EVALUATION_LEADS,
    TrainingConfig,
    _matrix,
    evaluate_predictions,
    holdout_coverage,
    release_gate,
    temporal_split,
)
from skycheck.clock import Clock, SystemClock
from skycheck.ml.weather_guidance import (
    GuidanceHistory,
    GuidanceIndex,
    GuidedFeatureBuilder,
    load_guidance,
)
from skycheck.ml.weather_model import (
    _MAX_EVALUATION_BYTES,
    _read_file,
    calibrated_probability,
    load_weather_model,
)


def reevaluate(
    csv_path: Path, artifact: Path, *, clock: Clock, guidance: GuidanceHistory | None = None
) -> dict[str, Any]:
    # Explicit research mode permits measuring a rejected candidate; it never
    # enables that candidate in the default runtime/worker loader.
    model = load_weather_model(artifact, allow_unreleased=True)
    if model is None:
        raise ValueError("candidate artifact failed integrity/schema validation")
    metadata = model.metadata
    raw_report = _read_file(
        artifact.resolve(strict=True), metadata.evaluation_file, _MAX_EVALUATION_BYTES
    )
    if hashlib.sha256(raw_report).hexdigest() != metadata.evaluation_sha256:
        raise ValueError("saved evaluation checksum differs from candidate metadata")
    saved = json.loads(raw_report)
    expected = {
        "model_sha256": metadata.model_sha256,
        "data_sha256": metadata.data_sha256,
        "feature_version": metadata.feature_version,
        "calibration": {
            "slope": metadata.calibration_slope,
            "intercept": metadata.calibration_intercept,
        },
    }
    if any(saved.get(key) != value for key, value in expected.items()):
        raise ValueError("candidate metadata and saved evaluation identity disagree")
    actual_guidance_hash = guidance.input_sha256 if guidance is not None else None
    if actual_guidance_hash != metadata.guidance_sha256 or (
        saved.get("guidance_sha256") != metadata.guidance_sha256
    ):
        raise ValueError("guidance archive hash differs from candidate metadata")
    history = load_history(csv_path)
    if history.input_sha256 != metadata.data_sha256:
        raise ValueError("evaluation archive hash differs from training archive")
    day = saved["split"].get("excluded_demo_day")
    config = TrainingConfig(
        train_start=metadata.train_start,
        train_end=metadata.train_end,
        validation_end=metadata.validation_end,
        test_end=metadata.test_end,
        data_kind=metadata.data_kind,
        model_version=metadata.model_version,
        seed=metadata.seed,
        sample_minutes=saved["split"].get("sample_minutes", 60),
        excluded_demo_day=date.fromisoformat(day) if day and day != "None" else None,
        max_false_alarm_rate=saved["release_gate"]["max_false_alarm_rate"],
    )
    dataset = build_dataset(
        history,
        leads_minutes=EVALUATION_LEADS,
        sample_minutes=config.sample_minutes,
        feature_builder=GuidedFeatureBuilder(history.observations, GuidanceIndex(guidance.records))
        if guidance is not None
        else None,
    )
    split = temporal_split(dataset.examples, config)
    # Offline batch scoring only: shared runtime loading already validated the
    # native booster. Actual runtime requests use its per-station input guards.
    raw = model._booster.predict(_matrix(split.test, dataset.feature_names))
    probabilities = [
        calibrated_probability(float(p), metadata.calibration_slope, metadata.calibration_intercept)
        for p in raw
    ]
    evaluation = evaluate_predictions(split.test, probabilities, train=split.train)
    evaluation["coverage_by_station_and_lead"] = holdout_coverage(
        dataset.coverage, split.test, config
    )
    gate = release_gate(
        evaluation, data_kind=config.data_kind, max_false_alarm_rate=config.max_false_alarm_rate
    )
    subgroups = None
    if guidance is not None:
        subgroups = guidance_evaluation(split.test, probabilities, train=split.train)
        if "matched_ablation" in saved:
            gate = qualify_guidance(
                evaluation,
                subgroups,
                saved["matched_ablation"],
                data_kind=config.data_kind,
                max_false_alarm_rate=config.max_false_alarm_rate,
                data_sha256=metadata.data_sha256,
            )
    return {
        **saved,
        "reevaluated_at": clock.now().isoformat(),
        "test": evaluation,
        "release_gate": gate,
        "quality": dataset.quality,
        "cohort_sha256": cohort_hash(split.test),
        **({"guidance_subgroups": subgroups} if subgroups is not None else {}),
        "reproduces_saved_test_metrics": evaluation == saved["test"],
        "reproduces_saved_release_gate": gate == saved["release_gate"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--csv", type=Path, default=Path("data/raw/iem/asos_metar_20241101_20261101.csv")
    )
    parser.add_argument("--artifact", type=Path, default=Path("models/artifacts/weather-v1"))
    parser.add_argument("--guidance", type=Path, nargs="+")
    parser.add_argument(
        "--output", type=Path, default=Path("evals/results/weather_reevaluated.json")
    )
    args = parser.parse_args()
    report = reevaluate(
        args.csv,
        args.artifact,
        clock=SystemClock(),
        guidance=load_guidance(args.guidance) if args.guidance else None,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    matched = report["reproduces_saved_test_metrics"] and report["reproduces_saved_release_gate"]
    print(
        json.dumps(
            {
                "report": str(args.output),
                "reproduced": matched,
                "release_gate": report["release_gate"],
            },
            indent=2,
        )
    )
    return 0 if matched else 1


if __name__ == "__main__":
    raise SystemExit(main())
