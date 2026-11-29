"""Independent temporal leakage, release-policy and native-pipeline checks."""

from __future__ import annotations

import csv
import hashlib
import json
import math
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from models.weather.dataset import ForecastExample
from models.weather.evaluate import reevaluate
from models.weather.metrics import binary_metrics
from models.weather.train import (
    EVALUATION_LEADS,
    TRAINING_LEADS,
    Candidate,
    TrainingConfig,
    _climatology,
    calibration_split,
    evaluate_predictions,
    fit_calibration,
    holdout_coverage,
    release_gate,
    temporal_split,
    train_pipeline,
)

from skycheck.clock import FixedClock
from skycheck.ml.weather_features import FEATURE_NAMES, FEATURE_VERSION
from skycheck.ml.weather_model import calibrated_probability

JAN1 = datetime(2025, 1, 1, tzinfo=UTC)
JAN4 = datetime(2025, 1, 4, tzinfo=UTC)
JAN6 = datetime(2025, 1, 6, tzinfo=UTC)
JAN8 = datetime(2025, 1, 8, tzinfo=UTC)
JUL1 = datetime(2025, 7, 1, tzinfo=UTC)
JUL4 = datetime(2025, 7, 4, tzinfo=UTC)
EVALUATED = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def config(**updates: Any) -> TrainingConfig:
    return replace(
        TrainingConfig(),
        train_start=JAN1,
        train_end=JAN4,
        validation_end=JAN8,
        test_end=JUL4,
        excluded_demo_day=None,
        **updates,
    )


def row(
    issue: datetime,
    *,
    lead: float = 60,
    label: int = 0,
    station: str = "KLAL",
    target: datetime | None = None,
    source: datetime | None = None,
    persistence: int | None = None,
) -> ForecastExample:
    valid = issue + timedelta(minutes=lead)
    return ForecastExample(
        station=station,
        issue_at=issue,
        valid_at=valid,
        target_observed_at=target if target is not None else valid,
        features=(float(lead), *([0.0] * (len(FEATURE_NAMES) - 1))),
        label=label,
        persistence=label if persistence is None else persistence,
        cause="low_visibility" if label else "none",
        source_max_at=source or issue,
    )


def test_temporal_split_has_disjoint_issue_times_and_purges_actual_label_overlap() -> None:
    train = row(JAN1 + timedelta(hours=1))
    val = row(JAN4 + timedelta(hours=1))
    test = row(JUL1 + timedelta(hours=1))
    split = temporal_split(
        [
            train,
            val,
            test,
            row(JAN4 - timedelta(hours=1)),  # exactly reaches train cutoff
            row(JAN8 - timedelta(hours=1)),  # exactly reaches validation cutoff
            row(JUL4 - timedelta(hours=1)),  # exactly reaches test end
            row(JAN4, target=JAN4 - timedelta(minutes=1)),  # stale label belongs to train
        ],
        config(),
    )
    assert split.train == (train,)
    assert split.validation == (val,)
    assert split.test == (test,)
    assert split.excluded["target_crosses_split_boundary"] == 4
    for values, start, end in (
        (split.train, JAN1, JAN4),
        (split.validation, JAN4, JAN8),
        (split.test, JAN8, JUL4),
    ):
        assert all(start <= item.issue_at < item.valid_at < end for item in values)
        assert all(start <= item.target_observed_at < end for item in values)


def test_intermediate_forty_minute_horizon_is_a_test_only_generalization_check() -> None:
    train40, val40, test40 = row(JAN1, lead=40), row(JAN4, lead=40), row(JUL1, lead=40)
    split = temporal_split([train40, val40, test40], config())
    assert not split.train and not split.validation and split.test == (test40,)
    assert split.excluded["intermediate_horizon_reserved_for_test"] == 2
    assert 40 not in TRAINING_LEADS and 40 in EVALUATION_LEADS


@pytest.mark.parametrize(
    "bad",
    [
        row(JAN1, source=JAN1 + timedelta(microseconds=1)),
        row(JAN1, target=JAN1 + timedelta(minutes=61)),
        row(JAN1, lead=-1),
        row(JAN1, lead=30),
    ],
)
def test_temporal_split_rejects_future_provenance_and_unsupported_horizons(
    bad: ForecastExample,
) -> None:
    with pytest.raises(ValueError):
        temporal_split([bad], config())


def test_split_discards_outside_range_without_moving_rows_into_other_partitions() -> None:
    split = temporal_split([row(JAN1 - timedelta(days=1)), row(JUL4)], config())
    assert not split.train and not split.validation and not split.test
    assert split.excluded["outside_requested_time_range"] == 2


def test_preselected_demo_day_is_excluded_on_issue_or_valid_date() -> None:
    selected = date(2025, 7, 2)
    split = temporal_split(
        [
            row(JUL1 + timedelta(days=1)),
            row(JUL1 + timedelta(hours=23), lead=120),
            row(JUL1),
        ],
        replace(config(), excluded_demo_day=selected),
    )
    assert len(split.test) == 1 and split.test[0].issue_at == JUL1
    assert split.excluded["previously_selected_demo_day"] == 2


@pytest.mark.parametrize(
    "change",
    [
        {"train_end": JAN1},
        {"train_end": JAN8},
        {"test_end": JAN8},
        {"train_start": JAN1.replace(tzinfo=None)},
    ],
)
def test_cutoffs_must_be_aware_and_strictly_chronological(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        temporal_split([], replace(config(), **change))


def test_climatology_fits_train_only_with_station_then_global_fallback_for_forty_minutes() -> None:
    training = [
        row(JAN1, lead=60, label=0),
        row(JAN1, lead=60, label=1),
        row(JAN1, lead=0, label=1),
        row(JAN1, lead=0, label=1),
        row(JAN1, station="KTPA", label=0),
        row(JAN1, station="KTPA", label=0),
    ]
    targets = [
        row(JUL1, lead=60),
        row(JUL1, lead=40),
        row(JUL1, lead=40, station="KTPA"),
        row(JUL1, lead=40, station="KORL"),
    ]
    assert _climatology(training, targets) == pytest.approx([0.5, 0.75, 0, 0.5])
    changed_gold_labels = [replace(item, label=1) for item in targets]
    assert _climatology(training, targets) == _climatology(training, changed_gold_labels)


def test_calibration_uses_the_earlier_validation_half_and_purges_boundary_targets() -> None:
    early = [row(JAN4 + timedelta(hours=1), label=0), row(JAN4 + timedelta(hours=2), label=1)]
    late = [row(JAN6 + timedelta(hours=1), label=0), row(JAN6 + timedelta(hours=2), label=1)]
    boundary_cross = row(JAN6 - timedelta(hours=1))
    diagnostic_zero = row(JAN4 + timedelta(hours=3), lead=0, label=1)
    calibration, selection, boundary = calibration_split(
        [*early, *late, boundary_cross, diagnostic_zero], config()
    )
    assert boundary == JAN6
    assert calibration == tuple(early) and selection == tuple(late)
    assert boundary_cross not in calibration and boundary_cross not in selection
    assert diagnostic_zero not in calibration and diagnostic_zero not in selection
    assert max(item.valid_at for item in calibration) < min(item.issue_at for item in selection)


@pytest.mark.parametrize(
    "rows",
    [
        [row(JAN4), row(JAN6)],
        [row(JAN4, label=0), row(JAN4 + timedelta(hours=1), label=1), row(JAN6, label=0)],
    ],
)
def test_calibration_and_selection_each_require_known_safe_and_danger_classes(
    rows: list[ForecastExample],
) -> None:
    with pytest.raises(ValueError, match="requires known safe and unsafe"):
        calibration_split(rows, config())


def test_platt_calibration_is_monotone_and_anti_predictive_scores_become_a_prior() -> None:
    labels = [0, 0, 1, 1] * 3
    probabilities = [0.1, 0.2, 0.8, 0.9] * 3
    slope, intercept = fit_calibration(labels, probabilities, seed=2026)
    assert math.isfinite(slope) and slope > 0 and abs(intercept) < 1e-5
    assert calibrated_probability(0.1, slope, intercept) < calibrated_probability(
        0.9, slope, intercept
    )
    reversed_slope, reversed_intercept = fit_calibration(
        [1, 1, 0, 0], [0.1, 0.2, 0.8, 0.9], seed=2026
    )
    assert reversed_slope == 0
    assert calibrated_probability(0.01, reversed_slope, reversed_intercept) == pytest.approx(0.5)
    assert calibrated_probability(0.99, reversed_slope, reversed_intercept) == pytest.approx(0.5)


def test_known_calibration_logit_parameters_have_the_expected_probability() -> None:
    assert calibrated_probability(0.5, 2, math.log(3)) == pytest.approx(0.75)
    assert calibrated_probability(0.3, 0, math.log(0.2 / 0.8)) == pytest.approx(0.2)


@pytest.mark.parametrize(
    "labels,probabilities",
    [
        ([], []),
        ([0, 0], [0.1, 0.2]),
        ([0, 2], [0.1, 0.2]),
        ([0, 1], [0.2]),
        ([0, 1], [math.nan, 0.5]),
        ([0, 1], [math.inf, 0.5]),
        ([0, 1], [-0.1, 0.5]),
        ([0, 1], [0.1, 1.1]),
    ],
)
def test_calibration_rejects_invalid_classes_alignment_and_probability_values(
    labels: list[int],
    probabilities: list[float],
) -> None:
    with pytest.raises(ValueError):
        fit_calibration(labels, probabilities, seed=2026)


def scores(probabilities: list[float], labels: list[int] | None = None) -> dict[str, Any]:
    return binary_metrics(labels or [0, 0, 1, 1], probabilities, threshold=0.30)


def passing_evaluation() -> dict[str, Any]:
    cohort = {
        "model": scores([0.1, 0.2, 0.8, 0.9]),
        "persistence": scores([0, 0, 0, 1]),
        "climatology": scores([0.5] * 4),
    }
    return {
        "forecast_only": deepcopy(cohort),
        "by_lead_minutes": {str(lead): deepcopy(cohort) for lead in (40, 60, 120, 180)},
        "summer_forecast_only": deepcopy(cohort),
    }


def test_release_gate_requires_real_data_and_measured_improvement_at_deployed_threshold() -> None:
    evidence = passing_evaluation()
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert gate["approved"] and not gate["reasons"]
    assert gate["operating_threshold"] == 0.30 and gate["comparison"].startswith("strict")
    synthetic = release_gate(evidence, data_kind="synthetic", max_false_alarm_rate=0.25)
    assert not synthetic["approved"]
    assert "synthetic_or_unverified_training_data" in synthetic["reasons"]


def test_always_red_cannot_pass_even_with_perfect_recall() -> None:
    evidence = passing_evaluation()
    for cohort in [evidence["forecast_only"], *evidence["by_lead_minutes"].values()]:
        cohort["model"] = scores([1, 1, 1, 1])
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert not gate["approved"] and "forecast_false_alarm_cap_failed" in gate["reasons"]


def test_equal_missed_danger_does_not_satisfy_the_strict_improvement_gate() -> None:
    evidence = passing_evaluation()
    evidence["forecast_only"]["model"] = deepcopy(evidence["forecast_only"]["persistence"])
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert "forecast_missed_danger_does_not_beat_persistence" in gate["reasons"]


def test_one_worse_lead_cannot_hide_behind_a_good_aggregate() -> None:
    evidence = passing_evaluation()
    evidence["by_lead_minutes"]["120"]["model"] = scores([0.1, 0.2, 0.1, 0.1])
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert not gate["approved"]
    assert "missed_danger_worse_than_persistence_at_120" in gate["reasons"]


def test_calibration_quality_and_forty_minute_evidence_are_release_requirements() -> None:
    evidence = passing_evaluation()
    evidence["forecast_only"]["model"] = scores([0.29, 0.29, 0.31, 0.31])
    del evidence["by_lead_minutes"]["40"]
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert not gate["approved"]
    assert "forecast_brier_does_not_beat_climatology" in gate["reasons"]
    assert "missing_test_horizon_40" in gate["reasons"]


def test_summer_requires_forecast_danger_and_safe_examples_not_zero_hour_diagnostics() -> None:
    evidence = passing_evaluation()
    evidence["by_lead_minutes"]["0"] = {"model": scores([1, 1, 0, 0])}
    assert release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)["approved"]
    evidence["summer"] = {"model": scores([0.1, 0.2, 0.8, 0.9])}
    evidence["summer_forecast_only"]["model"] = scores([0.1, 0.1], labels=[0, 0])
    gate = release_gate(evidence, data_kind="real_iem", max_false_alarm_rate=0.25)
    assert "summer_safe_or_danger_labels_missing" in gate["reasons"]


def test_holdout_coverage_uses_input_cohorts_including_unknown_examples() -> None:
    coverage = {
        "2025-07-01|40|KLAL": {
            "candidate_issues": 10,
            "unknown_current": 4,
            "unknown_target": 3,
            "known_before_partition_filters": 3,
        },
        "2025-07-01|40|KTPA": {"candidate_issues": 5, "unknown_current": 5},
        "2025-01-04|40|KLAL": {"candidate_issues": 1000},
        "2025-07-02|40|KLAL": {"candidate_issues": 1000},
    }
    result = holdout_coverage(
        coverage, [row(JUL1, lead=40)], replace(config(), excluded_demo_day=date(2025, 7, 2))
    )
    assert result["lead:40"]["candidate_issues"] == 15
    assert result["lead:40"]["scored_after_partition_filters"] == 1
    assert result["lead:40"]["scored_fraction_of_candidate_issues"] == pytest.approx(1 / 15)
    assert result["station:KTPA:lead:40"]["scored_fraction_of_candidate_issues"] == 0


def test_metric_report_distinguishes_zero_hour_and_summer_forecasts() -> None:
    examples = [
        row(JUL1, lead=0, label=1),
        row(JUL1, lead=60, label=0),
        row(JUL1 + timedelta(hours=1), lead=60, label=1),
    ]
    evaluation = evaluate_predictions(
        examples, [1, 0.1, 0.9], train=[row(JAN1), row(JAN1, label=1)]
    )
    assert evaluation["overall"]["model"]["set_size"] == 3
    assert evaluation["forecast_only"]["model"]["set_size"] == 2
    assert evaluation["summer_forecast_only"]["model"]["counts"]["positive"] == 1
    assert set(evaluation["by_lead_minutes"]) == {"0", "60"}


def write_synthetic_clusters(path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["station", "valid", "metar"])
        for start, days in ((JAN1, 7), (JUL1, 3)):
            for index in range(days * 24 * 3):
                at = start + timedelta(minutes=index * 20)
                visibility = 2 if at.hour % 2 else 10
                writer.writerow(
                    [
                        "LAL",
                        at.strftime("%Y-%m-%d %H:%M"),
                        f"KLAL {at:%d%H%M}Z 18010KT {visibility}SM BKN040 29/24 A3000",
                    ]
                )
    return path


def test_tiny_native_pipeline_exports_hash_bound_research_artifact_and_honest_report(
    tmp_path: Path,
) -> None:
    source = write_synthetic_clusters(tmp_path / "synthetic.csv")
    output = tmp_path / "bundle"
    settings = config(
        data_kind="synthetic", candidates=(Candidate(rounds=3, max_depth=2),), threads=1
    )
    report = train_pipeline(source, output, config=settings, clock=FixedClock(EVALUATED))
    assert report["data_kind"] == "synthetic" and not report["release_gate"]["approved"]
    assert "synthetic_or_unverified_training_data" in report["release_gate"]["reasons"]
    assert report["feature_version"] == FEATURE_VERSION
    assert report["data_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert report["test_date"] == EVALUATED.date().isoformat()
    assert report["split"]["train_size"] > 0 and report["split"]["calibration_size"] > 0
    assert report["split"]["selection_size"] > 0 and report["split"]["test_size"] > 0
    assert len(report["validation_candidates"]) == 1
    assert set(report["test"]["by_lead_minutes"]) == {"0", "40", "60", "120", "180"}
    json.dumps(report, allow_nan=False)
    metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["feature_names"] == list(FEATURE_NAMES)
    assert metadata["release_approved"] is False
    assert (
        metadata["model_sha256"]
        == hashlib.sha256((output / metadata["model_file"]).read_bytes()).hexdigest()
    )
    assert (
        metadata["evaluation_sha256"]
        == hashlib.sha256((output / "evaluation.json").read_bytes()).hexdigest()
    )
    assert json.loads((output / metadata["model_file"]).read_text(encoding="utf-8"))["learner"]
    reproduced = reevaluate(source, output, clock=FixedClock(EVALUATED))
    assert reproduced["reproduces_saved_test_metrics"]
    assert reproduced["reproduces_saved_release_gate"]
    assert not reproduced["release_gate"]["approved"]

    # Research loading must not allow a changed report to redefine the split,
    # baseline or release policy behind the evaluation hash.
    evaluation = output / "evaluation.json"
    original = evaluation.read_bytes()
    evaluation.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="evaluation checksum"):
        reevaluate(source, output, clock=FixedClock(EVALUATED))
    evaluation.write_bytes(original)
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="archive hash"):
        reevaluate(source, output, clock=FixedClock(EVALUATED))
