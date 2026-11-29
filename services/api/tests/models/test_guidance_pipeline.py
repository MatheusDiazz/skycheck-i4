"""Guidance integration preserves cohorts, requests the ETA and binds provenance."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from models.weather.dataset import build_dataset, load_history
from models.weather.evaluate import reevaluate
from models.weather.train import Candidate, TrainingConfig, train_pipeline

from skycheck.clock import FixedClock
from skycheck.ml.weather_features import FEATURE_NAMES
from skycheck.ml.weather_guidance import (
    GUIDANCE_FEATURE_NAMES,
    GuidanceHistory,
    GuidanceIndex,
    GuidedFeatureBuilder,
    load_guidance,
)
from skycheck.ml.weather_model import load_weather_model

JAN = datetime(2025, 1, 1, tzinfo=UTC)
JUL = datetime(2025, 7, 1, tzinfo=UTC)
NOW = datetime(2026, 11, 29, tzinfo=UTC)


def archive(tmp_path: Path) -> tuple[Path, Path, GuidanceHistory]:
    metars, guidance = tmp_path / "metars.csv", tmp_path / "lamp.csv"
    with metars.open("w", newline="") as stream, guidance.open("w", newline="") as other:
        obs, forecasts = csv.writer(stream), csv.writer(other)
        obs.writerow(["station", "valid", "metar"])
        forecasts.writerow(["station", "model", "runtime", "ftime", "cig", "vis", "lp1", "cp1"])
        for start, days in ((JAN, 8), (JUL, 4)):
            for minute in range(days * 24 * 60):
                if minute % 20:
                    continue
                at = start + timedelta(minutes=minute)
                vis = 2 if at.hour % 2 else 10
                obs.writerow(
                    ["LAL", at.isoformat(), f"KLAL {at:%d%H%M}Z 18010KT {vis}SM BKN040 29/24 A3000"]
                )
            for hour in range(-6, days * 24, 6):
                runtime = start + timedelta(hours=hour)
                for lead in range(1, 39):
                    target = runtime + timedelta(hours=lead)
                    unsafe = target.hour % 2
                    forecasts.writerow(
                        [
                            "KLAL",
                            "LAV",
                            runtime.isoformat(),
                            target.isoformat(),
                            2 if unsafe else 8,
                            2 if unsafe else 7,
                            80 if unsafe else 0,
                            80 if unsafe else 0,
                        ]
                    )
    return metars, guidance, load_guidance(guidance)


def test_optional_guidance_keeps_identical_rows_and_uses_each_actual_target(tmp_path: Path) -> None:
    source, _, guidance = archive(tmp_path)
    history = load_history(source)
    base = build_dataset(history, leads_minutes=(0, 40, 60))
    builder = GuidedFeatureBuilder(history.observations, GuidanceIndex(guidance.records))
    guided = build_dataset(history, leads_minutes=(0, 40, 60), feature_builder=builder)
    assert guided.feature_names == GUIDANCE_FEATURE_NAMES
    assert [replace(row, features=()) for row in guided.examples] == [
        replace(row, features=()) for row in base.examples
    ]
    for expected, actual in zip(base.examples, guided.examples, strict=True):
        assert actual.features[: len(FEATURE_NAMES)] == expected.features
        assert actual.source_max_at <= actual.issue_at
    at = JAN + timedelta(hours=12)
    vectors = [builder.build("KLAL", at, lead) for lead in (0, 40, 60)]
    assert all(vector is not None for vector in vectors)
    cig = GUIDANCE_FEATURE_NAMES.index("guidance_upper_cig_category")
    assert [vector.values[cig] for vector in vectors if vector is not None] == [8, 2, 2]


def test_guided_native_export_runtime_and_reevaluation_require_same_archive(tmp_path: Path) -> None:
    source, guidance_path, guidance = archive(tmp_path)
    settings = TrainingConfig(
        train_start=JAN,
        train_end=JAN + timedelta(days=3),
        validation_end=JAN + timedelta(days=7),
        test_end=JUL + timedelta(days=4),
        excluded_demo_day=None,
        data_kind="synthetic",
        model_version="guided-test",
        candidates=(Candidate(rounds=3, max_depth=2),),
        threads=1,
    )
    bundle = tmp_path / "bundle"
    report = train_pipeline(
        source, bundle, config=settings, clock=FixedClock(NOW), guidance=guidance
    )
    assert not report["release_gate"]["approved"]
    assert report["guidance_sha256"] == guidance.input_sha256
    assert load_weather_model(bundle) is None
    model = load_weather_model(bundle, allow_unreleased=True)
    assert model is not None
    builder = GuidedFeatureBuilder(
        load_history(source).observations, GuidanceIndex(guidance.records)
    )
    prediction = model.predict_station(
        "KLAL", issue_at=JUL, valid_at=JUL + timedelta(minutes=40.5), features=builder
    )
    assert prediction is not None
    assert prediction.fact.values["lead_minutes"] == 40.5
    assert prediction.fact.values["guidance_sha256"] == guidance.input_sha256
    missing = GuidedFeatureBuilder(load_history(source).observations, GuidanceIndex(()))
    assert (
        model.predict_station(
            "KLAL", issue_at=JUL, valid_at=JUL + timedelta(minutes=40.5), features=missing
        )
        is None
    )
    reproduced = reevaluate(source, bundle, clock=FixedClock(NOW), guidance=guidance)
    assert reproduced["reproduces_saved_test_metrics"]
    with pytest.raises(ValueError, match="guidance archive hash"):
        reevaluate(source, bundle, clock=FixedClock(NOW))
    guidance_path.write_bytes(guidance_path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="guidance archive hash"):
        reevaluate(source, bundle, clock=FixedClock(NOW), guidance=load_guidance(guidance_path))
    metadata = json.loads((bundle / "metadata.json").read_text())
    metadata["guidance_sha256"] = None
    (bundle / "metadata.json").write_text(json.dumps(metadata))
    assert load_weather_model(bundle, allow_unreleased=True) is None
