"""The frontend status is code-owned through success, rejection and fallback."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from skycheck.clock import FixedClock
from skycheck.contracts import Briefing, BriefingSentence, Color, Fact, Flight
from skycheck.llm.checker import BriefingDraft, finalize_briefing
from skycheck.llm.facts import build_facts
from skycheck.llm.presentation import (
    SummaryContextError,
    present_briefing,
    validate_summary_context,
)
from tests.llm.test_facts import NOW, sample_cycle, sample_flight


def input_briefing(color: Color = "red") -> tuple[Briefing, Flight]:
    cycle = sample_cycle()
    flight = sample_flight().model_copy(update={"status": color})
    cycle = cycle.model_copy(
        update={
            "stations": [
                obs.model_copy(update={"visibility_mi": 10, "ceiling_ft": 4000})
                for obs in cycle.stations
            ],
            "statuses": [
                cycle.statuses[0].model_copy(
                    update={
                        "color": color,
                        "weather_color": color,
                        "traffic_color": "green",
                        "p_below_limits": 0.2,
                        "hits": [],
                    }
                )
            ],
        }
    )
    facts = build_facts(cycle, flight=flight)
    selected = [
        next(f for f in facts if f.values.get("flight_id") == flight.id and "color" in f.values),
        next(f for f in facts if "station_icaos" in f.values),
        next(f for f in facts if "visibility_mi" in f.values),
        next(f for f in facts if "ceiling_ft" in f.values),
    ]
    briefing = finalize_briefing(
        BriefingDraft(sentences=[BriefingSentence(text=f.text, fact_ids=[f.id]) for f in selected]),
        facts=facts,
        color=color,
        flight_id=flight.id,
        clock=FixedClock(NOW),
        model="mock",
    )
    assert not briefing.fallback
    return briefing, flight


@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_frontend_gets_exactly_the_code_status_alongside_checked_summary(color: Color) -> None:
    briefing, flight = input_briefing(color)
    result = present_briefing(briefing, flight=flight)
    payload = result.to_payload()
    assert payload["status"] == color == result.status == flight.status
    assert payload["summary"] == " ".join(s.text for s in briefing.sentences)
    assert payload["sim"] is True and payload["fallback"] is False
    assert payload["flight_id"] == flight.id
    assert len(payload["sentences"]) == 4
    assert all(sentence["fact_ids"] for sentence in payload["sentences"])
    assert json.loads(json.dumps(payload))["status"] == color


@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_fact_list_fallback_keeps_the_code_status_and_drops_candidate_text(color: Color) -> None:
    briefing, flight = input_briefing(color)
    briefing = briefing.model_copy(
        update={
            "fallback": True,
            "fallback_reason": "provider unavailable",
            "sentences": [BriefingSentence(text="MODEL TEXT MUST NOT DISPLAY", fact_ids=["fake"])],
        }
    )
    result = present_briefing(briefing, flight=flight)
    assert result.status == color
    assert result.summary == "\n".join(f.text for f in briefing.facts)
    assert result.briefing.sentences == [] and result.briefing.fallback
    assert "MODEL TEXT" not in result.summary


def test_unchecked_or_tampered_summary_is_rechecked_before_presentation() -> None:
    briefing, flight = input_briefing()
    sentence = briefing.sentences[0].model_copy(update={"text": "Flight status is green."})
    tampered = briefing.model_copy(update={"sentences": [sentence, *briefing.sentences[1:]]})
    result = present_briefing(tampered, flight=flight)
    assert result.status == "red" and result.briefing.fallback
    assert "Flight status is green." not in result.summary


def test_summary_cannot_be_attached_to_another_flight() -> None:
    briefing, flight = input_briefing()
    with pytest.raises(SummaryContextError, match="belong"):
        present_briefing(briefing.model_copy(update={"flight_id": "SIM-OTHER"}), flight=flight)


@pytest.mark.parametrize("rule", ["NO_DATA", "NO_PREDICTION"])
def test_missing_evidence_cannot_be_styled_green(rule: str) -> None:
    briefing, flight = input_briefing("green")
    missing = Fact(
        id="missing",
        kind="freshness",
        text="Data is unavailable.",
        values={"rule_id": rule},
        source="Synthetic test",
        observed_at=NOW,
        sim=True,
    )
    with pytest.raises(SummaryContextError):
        present_briefing(
            briefing.model_copy(update={"facts": [*briefing.facts, missing]}), flight=flight
        )


def test_invalid_status_and_empty_route_fail_validation() -> None:
    briefing, flight = input_briefing()
    with pytest.raises(ValidationError):
        present_briefing(briefing, flight=flight.model_copy(update={"status": "blue"}))
    with pytest.raises(SummaryContextError, match="timed route"):
        present_briefing(briefing, flight=flight.model_copy(update={"timings": []}))


def test_missing_or_conflicting_overall_status_fact_is_rejected() -> None:
    briefing, flight = input_briefing()
    without_overall = [f for f in briefing.facts if "flight_id" not in f.values]
    with pytest.raises(SummaryContextError, match="explicit"):
        validate_summary_context(without_overall, flight=flight)
    with pytest.raises(SummaryContextError):
        validate_summary_context(
            briefing.facts, flight=flight.model_copy(update={"status": "green"})
        )


def test_unlabeled_sim_flight_fact_and_unrelated_route_fact_are_rejected() -> None:
    briefing, flight = input_briefing()
    sim = next(f for f in briefing.facts if "flight_id" in f.values)
    with pytest.raises(SummaryContextError, match="unlabeled"):
        validate_summary_context(
            [f.model_copy(update={"sim": False}) if f.id == sim.id else f for f in briefing.facts],
            flight=flight,
        )
    unrelated = sim.model_copy(update={"id": "unrelated", "values": {"segment_id": "MCO-TIX"}})
    with pytest.raises(SummaryContextError, match="unrelated"):
        validate_summary_context([*briefing.facts, unrelated], flight=flight)


def test_evidence_snapshot_is_detached_from_mutable_caller_values() -> None:
    briefing, flight = input_briefing()
    result = present_briefing(briefing, flight=flight)
    original = result.to_payload()
    briefing.facts[0].values["injected"] = "untrusted caller mutation"
    assert result.to_payload() == original
