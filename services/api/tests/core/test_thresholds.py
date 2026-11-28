"""Threshold provenance is a closed, runtime-enforced set of source labels."""

from __future__ import annotations

import math
from dataclasses import FrozenInstanceError
from typing import get_args, get_type_hints

import pytest

from skycheck.contracts import FeedName
from skycheck.core import thresholds as th


def test_source_annotation_is_the_literal_allowlist() -> None:
    assert set(get_args(th.ThresholdSource)) == {
        "FDOT plan p.3",
        "FDOT plan p.26",
        "SkyCheck spec",
        "FAA VFR/MVFR - CONFIRM",
        "TEAM DEMO SETTING",
    }
    assert get_type_hints(th.Threshold)["source"] == th.ThresholdSource
    constants = [v for v in vars(th).values() if isinstance(v, th.Threshold)]
    assert constants
    assert all(t.source in get_args(th.ThresholdSource) for t in constants)
    assert all(math.isfinite(t.value) and t.unit.strip() for t in constants)


@pytest.mark.parametrize("source", ["FAA", "unknown", "", "FAA VFR/MVFR", "TEAM DEMO SETTING "])
def test_unknown_sources_fail_at_runtime(source: str) -> None:
    with pytest.raises(ValueError):
        th.Threshold(3, "mi", source)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, True])
def test_nonfinite_thresholds_are_rejected(value: float) -> None:
    with pytest.raises(ValueError):
        th.Threshold(value, "mi", th.SPEC)


@pytest.mark.parametrize("unit", ["", " ", "\t"])
def test_empty_units_are_rejected(unit: str) -> None:
    with pytest.raises(ValueError):
        th.Threshold(3, unit, th.SPEC)


def test_thresholds_are_immutable_and_keep_existing_policy_values() -> None:
    with pytest.raises(FrozenInstanceError):
        th.VIS_MIN.value = 1  # type: ignore[misc]
    assert th.VIS_MIN.value == 3 and th.VIS_GREEN.value == 5
    assert th.CEIL_MIN.value == 1000 and th.CEIL_GREEN.value == 3000
    assert th.TS_RADIUS.value == 20
    assert th.P_BELOW_YELLOW.value == 0.3 and th.P_BELOW_RED.value == 0.6
    assert th.VIS_MIN.source == th.FDOT_P26
    assert th.CEIL_MIN.source == th.CEIL_GREEN.source == th.FAA_CONFIRM


@pytest.mark.parametrize("feed", get_args(FeedName))
def test_feed_age_conversion_remains_consistent(feed: FeedName) -> None:
    expected = th.TRAFFIC_MAX_AGE.value if feed == "traffic" else th.FEED_FETCH_MAX_AGE.value * 60
    assert th.feed_max_age_s(feed) == expected
