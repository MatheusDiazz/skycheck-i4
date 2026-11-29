"""Qualification on an identical cohort, including the actually served domain."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from models.weather.dataset import ForecastExample, cohort_hash
from models.weather.train import evaluate_predictions, release_gate
from skycheck.ml.weather_guidance import GUIDANCE_FEATURE_NAMES


def guidance_evaluation(
    rows: Sequence[ForecastExample],
    probabilities: Sequence[float],
    *,
    train: Sequence[ForecastExample],
) -> dict[str, Any]:
    index = GUIDANCE_FEATURE_NAMES.index("guidance_available")
    reports: dict[str, Any] = {}
    for value, name in ((1, "available"), (0, "missing")):
        indexes = [i for i, row in enumerate(rows) if row.features[index] == value]
        reports[name] = evaluate_predictions(
            [rows[i] for i in indexes], [probabilities[i] for i in indexes], train=train
        )
    reports["cohort_sha256"] = cohort_hash(tuple(rows))
    reports["missing_runtime_policy"] = "NO_PREDICTION; no observation-only fallback"
    return reports


def qualify_guidance(
    evaluation: dict[str, Any],
    subgroups: dict[str, Any],
    matched: dict[str, Any],
    *,
    data_kind: str,
    max_false_alarm_rate: float,
    data_sha256: str,
) -> dict[str, Any]:
    gate = release_gate(evaluation, data_kind=data_kind, max_false_alarm_rate=max_false_alarm_rate)
    reasons = list(gate["reasons"])
    served = release_gate(
        subgroups["available"], data_kind=data_kind, max_false_alarm_rate=max_false_alarm_rate
    )
    reasons.extend(f"guidance_available:{reason}" for reason in served["reasons"])
    if (
        matched.get("data_sha256") != data_sha256
        or matched.get("cohort_sha256") != (subgroups["cohort_sha256"])
    ):
        reasons.append("matched_ablation_cohort_mismatch")
    current = evaluation["forecast_only"]["model"]["metrics"]
    baseline = matched["test"]["forecast_only"]["model"]["metrics"]
    if (
        current["missed_danger_rate"] is None
        or baseline["missed_danger_rate"] is None
        or (current["missed_danger_rate"] >= baseline["missed_danger_rate"])
    ):
        reasons.append("does_not_improve_matched_ablation_missed_danger")
    if (
        current["brier_score"] is None
        or baseline["brier_score"] is None
        or (current["brier_score"] > baseline["brier_score"])
    ):
        reasons.append("brier_worse_than_matched_ablation")
    return {
        **gate,
        "approved": not reasons,
        "reasons": reasons,
        "matched_ablation_model_sha256": matched["model_sha256"],
        "matched_ablation_cohort_sha256": matched.get("cohort_sha256"),
        "requires_guidance_available": True,
    }
