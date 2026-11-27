"""`POST /api/flights/{id}/question` (M9): the dispatcher asks, the facts answer.

What this does and does not do:

* The answer is written by `llm.qa.answer_question` from the flight's facts (the same ones the
  briefing gets, from the same re-aged CycleResult) plus, when the question asks for it, a
  code-computed what-if. The LLM never decides a color, a time or an action (rule 1).
* The what-if comes only from `parse_what_if` -> `resolve_departure` -> a real re-run of timing
  and rules against the latest cycle (`AlternativeEvaluator`: the cycle's own statuses at now and
  +60/+120/+180 min, with the same NO_DATA / NO_PREDICTION / freshness rules). A time beyond the
  cycle's horizon is red, never extrapolated. A departure more than `WHATIF_MAX_SHIFT` from now,
  in the past, or to a destination the route does not allow is NOT computed, and the answer says
  so through a fact.
* A question that looks like an injection is answered by the plain fact list (no what-if is
  computed from it).
* Nothing here writes a decision or changes a flight (rule 6). The question text is never logged
  (length and a hash prefix only).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from skycheck.api.alternatives import AlternativeEvaluator
from skycheck.contracts import (
    Answer,
    Color,
    CycleResult,
    Fact,
    FlightDetail,
    WhatIf,
)
from skycheck.core.alternatives import ALTERNATE_DESTINATION, ALTERNATE_ROUTES
from skycheck.llm import qa

LOG = logging.getLogger(__name__)

#: A what-if departure further than this from "now" (either way) is not computed.
WHATIF_MAX_SHIFT = timedelta(hours=6)
_ALIASES = {"MLB": "SPC"}  # Melbourne is the route end SPC on ORL-SPC


def _max_shift() -> timedelta:
    bound = getattr(qa, "QA_WHATIF_MAX_SHIFT", None)  # the llm lane may define a tighter bound
    return min(WHATIF_MAX_SHIFT, bound) if isinstance(bound, timedelta) else WHATIF_MAX_SHIFT


def _allowed_destinations(detail: FlightDetail) -> set[str]:
    f = detail.flight
    out = {f.destination}
    if f.route_id in ALTERNATE_ROUTES and f.destination in ALTERNATE_DESTINATION:
        out.add(ALTERNATE_DESTINATION[f.destination])
    return out


def not_computed_fact(flight_id: str, reason: str, at: datetime) -> Fact:
    """Tells the answer (and the reader) that a requested scenario was NOT computed."""
    return Fact(
        id=f"F-RULE-{flight_id}-WHATIF-NOT-COMPUTED",
        kind="rule",
        text=f"What-if not computed: {reason}",
        values={"scenario": "not-computed", "flight_id": flight_id, "reason": reason},
        source="SkyCheck what-if (code)",
        observed_at=at,
        sim=True,
    )


def compute_what_if(
    question: str,
    detail: FlightDetail,
    result: CycleResult,
    data_dir: Path,
    now: datetime,
    evidence: Sequence[str],
) -> tuple[WhatIf | None, str | None]:
    """(what-if, None), (None, None) when nothing was asked, or (None, why-not-computed)."""
    req = qa.parse_what_if(question)
    if req is None:
        return None, None
    flight = detail.flight
    departure = flight.departure_at
    if req.changes_departure:
        resolved = qa.resolve_departure(req, now=now, scheduled_departure=flight.departure_at)
        if resolved is None:
            return None, "the requested departure time could not be read"
        departure = resolved
    destination = flight.destination
    if req.destination is not None:
        wanted = _ALIASES.get(req.destination.upper(), req.destination.upper())
        if wanted not in _allowed_destinations(detail):
            allowed = ", ".join(sorted(_allowed_destinations(detail)))
            return (
                None,
                f"{req.destination.upper()} is not a destination for this route ({allowed})",
            )
        destination = wanted
    if flight.state in ("airborne", "landed"):
        return None, "the flight has already departed"
    if departure < now:
        return None, "the requested departure is in the past"
    if abs(departure - now) > _max_shift():
        hours = int(_max_shift().total_seconds() // 3600)
        return None, f"the requested departure is more than {hours} h from now"
    if departure == flight.departure_at and destination == flight.destination:
        return None, None  # nothing changes: the current facts already answer it
    candidate = flight.model_copy(update={"departure_at": departure, "destination": destination})
    evaluated, segment_colors = AlternativeEvaluator(result, data_dir).with_segments(candidate)
    colors: dict[str, Color] = dict(segment_colors)
    return (
        WhatIf(
            departure_at=departure,
            destination=destination,
            color=evaluated.status,
            segment_colors=colors,
            fact_ids=list(evidence),
        ),
        None,
    )


def answer(
    detail: FlightDetail,
    question: str,
    *,
    result: CycleResult,
    facts: Sequence[Fact],
    color: Color,
    segment_colors: Mapping[str, Color],
    provider: Any,
    cache: Any,
    now: datetime,
    data_dir: Path,
) -> Answer:
    flight_id = detail.flight.id
    LOG.info(
        "question flight=%s len=%d sha=%s",
        flight_id,
        len(question),
        hashlib.sha256(question.encode()).hexdigest()[:12],
    )
    extra: list[Fact] = []
    what_if: WhatIf | None = None
    if not qa.question_injection_heuristic(question):
        known = {f.id for f in facts}
        evidence = sorted(
            {fid for s in detail.statuses_at_eta for h in s.hits for fid in h.fact_ids} & known
        )
        try:
            what_if, why = compute_what_if(question, detail, result, data_dir, now, evidence)
        except Exception:  # unknown is not green: say it was not computed
            LOG.exception("what-if for %s failed", flight_id)
            what_if, why = None, "the scenario could not be evaluated"
        if why is not None:
            extra.append(not_computed_fact(flight_id, why, now))
    return qa.answer_question(
        detail,
        question,
        [*facts, *extra],
        what_if,
        flight_color=color,
        segment_colors=segment_colors,
        provider=provider,
        cache=cache,
        now=now,
        flight_id=flight_id,
    )
