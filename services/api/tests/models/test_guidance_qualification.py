"""Independent imperfect scores guard comparative and served-domain qualification."""

from __future__ import annotations

from copy import deepcopy

import pytest
from models.weather.guidance_evaluation import qualify_guidance
from models.weather.metrics import binary_metrics


def evidence() -> dict:
    scores = {
        name: binary_metrics([1, 1, 0, 0], probabilities, threshold=0.3)
        for name, probabilities in (
            ("model", [0.9, 0.9, 0.1, 0.1]),
            ("persistence", [1, 0, 0, 0]),
            ("climatology", [0.5, 0.5, 0.5, 0.5]),
        )
    }
    return {
        "forecast_only": deepcopy(scores),
        "by_lead_minutes": {str(lead): deepcopy(scores) for lead in (40, 60, 120, 180)},
        "summer_forecast_only": deepcopy(scores),
    }


def test_improvement_requires_both_release_and_matched_cohort_skill() -> None:
    evaluation = evidence()
    matched = {
        "test": evidence(),
        "data_sha256": "raw",
        "cohort_sha256": "cohort",
        "model_sha256": "ablation",
    }
    matched["test"]["forecast_only"]["model"] = binary_metrics(
        [1, 1, 0, 0], [0.9, 0.2, 0.1, 0.1], threshold=0.3
    )
    subgroups = {"available": evidence(), "cohort_sha256": "cohort"}
    options = {"data_kind": "real_iem", "max_false_alarm_rate": 0.25, "data_sha256": "raw"}
    gate = qualify_guidance(evaluation, subgroups, matched, **options)
    assert gate["approved"] and gate["requires_guidance_available"]
    assert gate["matched_ablation_model_sha256"] == "ablation"
    matched["cohort_sha256"] = "different-labels-or-identities"
    assert (
        "matched_ablation_cohort_mismatch"
        in qualify_guidance(evaluation, subgroups, matched, **options)["reasons"]
    )


@pytest.mark.parametrize("failure", ["equal_skill", "better_brier", "unsafe_subgroup", "synthetic"])
def test_good_aggregate_cannot_hide_an_unqualified_comparison_or_subgroup(failure: str) -> None:
    evaluation = evidence()
    matched = {
        "test": evidence(),
        "data_sha256": "raw",
        "cohort_sha256": "same",
        "model_sha256": "ablation",
    }
    matched["test"]["forecast_only"]["model"] = binary_metrics(
        [1, 1, 0, 0], [0.9, 0.2, 0.1, 0.1], threshold=0.3
    )
    subgroups = {"available": evidence(), "cohort_sha256": "same"}
    if failure == "equal_skill":
        matched["test"] = evidence()
    elif failure == "better_brier":
        matched["test"]["forecast_only"]["model"] = binary_metrics(
            [1, 1, 0, 0], [1, 1, 0, 0], threshold=0.3
        )
    elif failure == "unsafe_subgroup":
        subgroups["available"]["by_lead_minutes"].pop("40")
    result = qualify_guidance(
        evaluation,
        subgroups,
        matched,
        data_kind="synthetic" if failure == "synthetic" else "real_iem",
        max_false_alarm_rate=0.25,
        data_sha256="raw",
    )
    assert not result["approved"] and result["reasons"]
