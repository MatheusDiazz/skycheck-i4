"""Internal summary result with the authoritative code status for frontend styling.

This is a lane-local adapter, not a replacement shared HTTP contract. DATA must
promote the response additions into contracts.py and regenerate frontend types
when wiring the M4 endpoint. The Gemini output schema contains sentences only.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from skycheck.clock import FixedClock
from skycheck.contracts import SEVERITY, Briefing, Color, Fact, Flight
from skycheck.llm.checker import BriefingDraft, finalize_briefing


class SummaryContextError(ValueError):
    """The supplied facts and authoritative flight state cannot be presented together."""


def validate_summary_context(facts: Sequence[Fact], *, flight: Flight) -> None:
    """Reject inconsistent inputs; never infer or replace the rule engine's color.

    An upstream NO_DATA/NO_PREDICTION inconsistency must be corrected by the code
    status pipeline. Returning a green style for such an input is never allowed.
    """
    flight = Flight.model_validate_json(flight.model_dump_json())
    if not facts or len({f.id for f in facts}) != len(facts):
        raise SummaryContextError("summary requires nonempty, uniquely identified facts")
    timed_segments = {timing.segment_id for timing in flight.timings}
    if not timed_segments:
        raise SummaryContextError("summary requires the flight's timed route")
    has_flight_status = False
    for fact in facts:
        fact_flight = fact.values.get("flight_id")
        fact_segment = fact.values.get("segment_id")
        fact_color = fact.values.get("color")
        if any(
            isinstance(value, float) and not math.isfinite(value) for value in fact.values.values()
        ):
            raise SummaryContextError("summary facts contain a non-finite number")
        if fact_flight is not None and (fact_flight != flight.id or not fact.sim):
            raise SummaryContextError("summary facts have a foreign or unlabeled SIM flight")
        if fact_segment is not None and fact_segment not in timed_segments:
            raise SummaryContextError("summary facts have an unrelated segment")
        if fact_flight == flight.id and fact_segment is None and fact_color is not None:
            if fact_color != flight.status:
                raise SummaryContextError("summary facts disagree with the code flight status")
            has_flight_status = True
        if fact_color in SEVERITY and SEVERITY[fact_color] > SEVERITY[flight.status]:
            raise SummaryContextError("flight status is less cautious than its evidence")
        missing = fact.values.get("rule_id") == "NO_DATA" or (
            fact.values.get("data_state") == "unavailable"
            and fact.values.get("rule_id") != "NO_PREDICTION"
        )
        if missing and flight.status != "red":
            raise SummaryContextError("NO_DATA requires a code-decided red flight status")
        if fact.values.get("rule_id") == "NO_PREDICTION" and flight.status == "green":
            raise SummaryContextError("green requires a code prediction")
    if not has_flight_status:
        raise SummaryContextError("summary requires an explicit code flight-status fact")


@dataclass(frozen=True)
class SummaryPresentation:
    """Service result; status always comes from Flight.status, never model JSON."""

    status: Color
    summary: str
    briefing: Briefing

    def to_payload(self) -> dict[str, Any]:
        """Proposed M4 payload, including existing citations/fallback/SIM metadata."""
        return {
            **self.briefing.model_dump(mode="json"),
            "status": self.status,
            "summary": self.summary,
        }


def present_briefing(briefing: Briefing, *, flight: Flight) -> SummaryPresentation:
    """Package checked prose or raw facts alongside one of the three fixed statuses."""
    flight = Flight.model_validate_json(flight.model_dump_json())
    briefing = Briefing.model_validate_json(briefing.model_dump_json())
    if briefing.flight_id != flight.id:
        raise SummaryContextError("briefing does not belong to this flight")
    validate_summary_context(briefing.facts, flight=flight)
    if briefing.fallback:
        # Never display candidate model text on a fact-list fallback.
        briefing = briefing.model_copy(update={"sentences": []})
    else:
        briefing = finalize_briefing(
            BriefingDraft.model_construct(sentences=briefing.sentences),
            facts=briefing.facts,
            color=flight.status,
            flight_id=flight.id,
            clock=FixedClock(briefing.generated_at),
            model=briefing.model,
        )
    summary = (
        "\n".join(fact.text for fact in briefing.facts)
        if briefing.fallback
        else " ".join(sentence.text for sentence in briefing.sentences)
    )
    return SummaryPresentation(status=flight.status, summary=summary, briefing=briefing)
