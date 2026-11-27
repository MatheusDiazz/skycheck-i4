"""A tiny stand-in for `skycheck.core.rules`, used ONLY when the real module is not importable.

It follows the agreed interface (`SegmentInputs`, `evaluate_segment`) and applies just the
no-data rule, so the cycle wiring can be tested before the models lane's rules are merged.
It decides no weather colors. Tests that need real colors use the real module.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import pytest

from skycheck.contracts import HazardArea, RuleHit, SegmentStatus, StationObs
from skycheck.core import fact_ids


@dataclass(frozen=True)
class SegmentInputs:
    segment_id: str
    valid_at: datetime
    stations: list[str]
    borrowed_station: bool
    obs_by_icao: Mapping[str, StationObs]
    station_coords: Mapping[str, tuple[float, float]]
    line: Sequence[tuple[float, float]]
    hazards: Sequence[HazardArea] = ()
    failed_feeds: frozenset[str] = frozenset()
    p_below_limits: float | None = None
    prediction_cause: str | None = None
    extra_hits: Sequence[RuleHit] = ()
    traffic_hits: Sequence[RuleHit] = ()


def _unusable(obs: StationObs, at: datetime) -> bool:
    return (
        obs.missing
        or obs.observed_at is None
        or obs.visibility_mi is None
        or not obs.sky_reported
        or (at - obs.observed_at).total_seconds() > 90 * 60
    )


def evaluate_segment(inp: SegmentInputs) -> SegmentStatus:
    bad = [i for i in inp.stations if _unusable(inp.obs_by_icao[i], inp.valid_at)]
    fids = [fact_ids.freshness(i, inp.valid_at) for i in bad]
    fids += [fact_ids.freshness(f, inp.valid_at) for f in sorted(inp.failed_feeds)]
    hits = [
        RuleHit(
            rule_id="NO_PREDICTION",
            color="yellow",
            message="no forecast model yet",
            threshold_source="SkyCheck spec",
        )
    ]
    if fids:
        hits.insert(
            0,
            RuleHit(
                rule_id="NO_DATA",
                color="red",
                message="data missing or stale",
                threshold_source="SkyCheck spec",
                fact_ids=fids,
            ),
        )
    return SegmentStatus(
        segment_id=inp.segment_id,
        valid_at=inp.valid_at,
        color="red" if fids else "yellow",
        weather_color="red" if fids else "green",
        traffic_color="green",
        hits=hits,
        p_below_limits=None,
        stations=list(inp.stations),
        missing_stations=bad,
        borrowed_station=inp.borrowed_station,
    )


@pytest.fixture
def rules_module(monkeypatch: pytest.MonkeyPatch) -> str:
    """Use the real rules when present, else this stand-in. Returns "real" or "fake"."""
    if importlib.util.find_spec("skycheck.core.rules") is not None:
        return "real"
    mod = types.ModuleType("skycheck.core.rules")
    mod.SegmentInputs = SegmentInputs  # type: ignore[attr-defined]
    mod.evaluate_segment = evaluate_segment  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "skycheck.core.rules", mod)
    return "fake"
