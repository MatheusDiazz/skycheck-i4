"""Seal guidance qualification after identical-cohort, no-refit comparisons."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from models.weather.evaluate import reevaluate
from models.weather.guidance_evaluation import qualify_guidance
from skycheck.clock import SystemClock
from skycheck.ml.weather_guidance import load_guidance
from skycheck.ml.weather_model import WeatherModelMetadata


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--ablation", type=Path, required=True)
    parser.add_argument("--guidance", type=Path, nargs="+", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    clock = SystemClock()
    matched = reevaluate(args.csv, args.ablation, clock=clock)
    if not matched["reproduces_saved_test_metrics"]:
        raise ValueError("matched ablation does not reproduce its saved metrics")
    report = reevaluate(args.csv, args.artifact, clock=clock, guidance=load_guidance(args.guidance))
    if not report["reproduces_saved_test_metrics"]:
        raise ValueError("guided candidate does not reproduce its saved metrics")
    # Keep only the evidence needed for a stable, identical-cohort comparison.
    report["matched_ablation"] = {
        key: matched[key] for key in ("test", "data_sha256", "model_sha256", "cohort_sha256")
    }
    report["release_gate"] = qualify_guidance(
        report["test"],
        report["guidance_subgroups"],
        report["matched_ablation"],
        data_kind=report["data_kind"],
        max_false_alarm_rate=report["release_gate"]["max_false_alarm_rate"],
        data_sha256=report["data_sha256"],
    )
    report.pop("reproduces_saved_test_metrics", None)
    report.pop("reproduces_saved_release_gate", None)
    metadata_path = args.artifact / "metadata.json"
    metadata = WeatherModelMetadata.model_validate_json(metadata_path.read_bytes())
    evaluation_path = args.artifact / metadata.evaluation_file
    text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    evaluation_path.write_text(text, encoding="utf-8")
    updates: dict[str, Any] = {
        "evaluation_sha256": hashlib.sha256(evaluation_path.read_bytes()).hexdigest(),
        "release_approved": report["release_gate"]["approved"],
    }
    sealed = WeatherModelMetadata.model_validate({**metadata.model_dump(), **updates})
    metadata_path.write_text(sealed.model_dump_json(indent=2) + "\n", encoding="utf-8")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(text, encoding="utf-8")
    print(
        json.dumps({"report": str(args.report), "release_gate": report["release_gate"]}, indent=2)
    )
    return 0 if sealed.release_approved else 1


if __name__ == "__main__":
    raise SystemExit(main())
