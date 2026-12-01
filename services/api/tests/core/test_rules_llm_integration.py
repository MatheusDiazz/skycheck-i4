"""Cross-lane checks when the separate M4 LLM contribution is available.

M2 alone skips this module. In the combined M2+M4 checkout it exercises the real
rules -> CycleResult -> fact builder -> MockProvider -> checker -> status payload.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest

from skycheck.clock import FixedClock
from skycheck.contracts import (
    CycleResult,
    Fact,
    FeedName,
    FeedStatus,
    Flight,
    FlightSegmentTiming,
    SegmentInfo,
    StationObs,
)
from skycheck.core.rules import evaluate_segment
from skycheck.llm.gemini import MockProvider, MockRequest

summary_api = pytest.importorskip(
    "skycheck.llm.briefing", reason="separate M4 contribution required"
)
NOW = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)


def response(request: MockRequest) -> dict[str, Any]:
    raw = request.prompt.split("FACTS_JSON follows as one JSON value:", 1)[1].lstrip()
    payload, _ = json.JSONDecoder().raw_decode(raw)
    facts = [Fact.model_validate(f) for f in payload["facts"]]
    limits = [f for f in facts if f.values.get("rule_id") == "NO_PREDICTION"]
    selected = [
        *limits,
        next(f for f in facts if "visibility_mi" in f.values),
        next(f for f in facts if "color" in f.values and "flight_id" in f.values),
        next(f for f in facts if f.kind == "timing"),
    ]
    if len(selected) == 3:
        selected.append(next(f for f in facts if "ceiling_ft" in f.values))
    return {"sentences": [{"text": f.text, "fact_ids": [f.id]} for f in selected]}


@pytest.mark.parametrize(
    ("visibility", "probability", "age_minutes", "checked", "color", "fallback"),
    [
        (10, 0.1, 5, True, "green", False),
        (2, 0.1, 5, True, "red", False),
        (10, None, 5, True, "yellow", False),
        (None, 0.1, 5, True, "red", True),
        (10, 0.1, 91, True, "red", True),
        (10, 0.1, 5, False, "red", True),
    ],
)
def test_rules_evidence_reaches_checked_summary_and_frontend_status(
    visibility: float | None,
    probability: float | None,
    age_minutes: int,
    checked: bool,
    color: str,
    fallback: bool,
) -> None:
    segment = SegmentInfo(segment_id="LAL-TPA", stations=["KLAL"])
    observations = [
        StationObs(
            icao="KLAL",
            missing=False,
            observed_at=NOW - timedelta(minutes=age_minutes),
            age_s=age_minutes * 60,
            visibility_mi=visibility,
            sky_reported=True,
            ceiling_ft=4000,
        )
    ]
    status = evaluate_segment(
        segment,
        observations,
        valid_at=NOW,
        traffic_color="green",
        p_below_limits=probability,
        hazards_checked=checked,
        freshness_hits=(),
    )
    assert status.color == color
    cycle = CycleResult(
        cycle_id="synthetic-integration",
        generated_at=NOW,
        valid_at=NOW,
        written_at=NOW,
        source="replay",
        feeds=[
            FeedStatus(
                feed=feed,
                ok=True,
                stale=False,
                age_s=0,
                last_success_at=NOW,
            )
            for feed in get_args(FeedName)
        ],
        stations=observations,
        segments=[segment],
        statuses=[status],
    )
    flight = Flight(
        id="SIM-TEST",
        route_id="ORL-TPA",
        departure_at=NOW,
        cruise_mph=150,
        cruise_alt_ft=2000,
        timings=[
            FlightSegmentTiming(
                segment_id=segment.segment_id,
                enter_at=NOW,
                exit_at=NOW + timedelta(minutes=10),
            )
        ],
        status=status.color,
        state="scheduled",
    )
    provider = MockProvider(responder=response)
    result = summary_api.generate_summary(
        cycle,
        flight,
        provider=provider,
        model="mock",
        clock=FixedClock(NOW),
    )
    assert result.status == color == result.to_payload()["status"]
    assert result.briefing.fallback == fallback
    if fallback:
        assert not provider.calls
        assert result.briefing.sentences == []
        assert "NO_DATA" in result.briefing.fallback_reason
    else:
        assert len(provider.calls) == 1
        assert all(s.fact_ids for s in result.briefing.sentences)
        assert any(f.values.get("color") == color for f in result.briefing.facts)
