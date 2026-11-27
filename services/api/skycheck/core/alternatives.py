"""'Suggest alternative' (M9): search departure shifts and the alternate destination.

Pure and deterministic. This module never decides a color (rule 1): the injected `evaluate`
re-runs timing and the WHOLE rule set (weather, traffic, freshness, prediction) for a candidate
and returns the flight with status and timings filled. An option is kept only when that
status is green. A failing evaluator counts as red (rule 2: unknown is red).

It only PROPOSES (rule 6): no decision is written and no flight state changes. The dispatcher
picks an option (or none) and goes through the normal decision flow.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

from skycheck.contracts import AlternativeOption, AlternativesResponse, Fact, Flight
from skycheck.core import fact_ids
from skycheck.core import thresholds as th

LOG = logging.getLogger(__name__)

Evaluate = Callable[[Flight], Flight]
"""Re-runs timing + rules at the candidate's ETAs; returns the flight with status + timings."""

# Alternate destinations (routes.geojson: ORL-SPC ends at MLB, with MCO-TIX as the alternate).
# "SPC" is the canonical route end for Melbourne (ROUTE_END_WAYPOINT in core/conflict.py).
ALTERNATE_DESTINATION: Mapping[str, str] = {"SPC": "TIX", "MLB": "TIX", "TIX": "MLB"}
ALTERNATE_ROUTES: frozenset[str] = frozenset({"ORL-SPC"})

DEPARTED_NOTE = "flight already departed"
NONE_PASS_NOTE = (
    f"no option within ±{int(th.ALT_SHIFT_MAX.value)} min passes every check"
    " — hold or decide manually"
)


def _alternate(flight: Flight) -> str | None:
    if flight.route_id not in ALTERNATE_ROUTES:
        return None
    return ALTERNATE_DESTINATION.get(flight.destination)


def candidates(flight: Flight, now: datetime) -> list[tuple[int, str, str]]:
    """(shift_min, destination, route_id) in preference order.

    Order: smallest |shift|, later before earlier on ties, same destination before alternate.
    The unchanged flight (shift 0, same destination) is not a candidate. Nothing departs before
    now + ALT_MIN_LEAD.
    """
    earliest = now + timedelta(minutes=th.ALT_MIN_LEAD.value)
    shifts = [0, *th.ALT_SHIFTS_MIN, *(-s for s in th.ALT_SHIFTS_MIN)]
    dests = [flight.destination]
    alt = _alternate(flight)
    if alt is not None:
        dests.append(alt)
    out: list[tuple[int, str, str]] = []
    for shift in shifts:
        for dest in dests:
            if shift == 0 and dest == flight.destination:
                continue
            if flight.departure_at + timedelta(minutes=shift) < earliest:
                continue
            out.append((shift, dest, flight.route_id))
    out.sort(key=lambda c: (abs(c[0]), c[0] < 0, c[1] != flight.destination))
    return out


def _safe_evaluate(evaluate: Evaluate, candidate: Flight) -> Flight | None:
    """The evaluated flight only if it is a sound, green answer for THIS candidate."""
    try:
        result = evaluate(candidate)
    except Exception:  # unknown is red (rule 2): never green by accident
        LOG.exception("alternative evaluation failed for %s", candidate.id)
        return None
    if not isinstance(result, Flight):
        return None
    if (
        result.id != candidate.id
        or result.departure_at != candidate.departure_at
        or result.destination != candidate.destination
        or result.route_id != candidate.route_id
        or not result.timings
    ):
        LOG.warning("alternative evaluator answered a different flight for %s", candidate.id)
        return None
    return result if result.status == "green" else None


def _facts(
    flight: Flight, departure_at: datetime, destination: str, result: Flight, now: datetime
) -> list[Fact]:
    """One code-made fact per segment of THIS alternative (its own enter/exit times), so the
    option's fact_ids resolve (the original flight's timing facts do not cover MCO-TIX)."""
    out: list[Fact] = []
    for t in result.timings:
        enter, leave = t.enter_at.astimezone(UTC), t.exit_at.astimezone(UTC)
        out.append(
            Fact(
                id=fact_ids.alternative(flight.id, departure_at, destination, t.segment_id),
                kind="timing",
                text=(
                    f"Alternative for {flight.id}: departing {departure_at:%H:%MZ} to "
                    f"{destination}, {t.segment_id} from {enter:%H:%MZ} to {leave:%H:%MZ}; "
                    f"evaluated {result.status}"
                ),
                values={
                    "segment_id": t.segment_id,
                    "enter_at_z": f"{enter:%H:%MZ}",
                    "exit_at_z": f"{leave:%H:%MZ}",
                    "status": result.status,
                    "destination": destination,
                },
                source="SkyCheck alternatives (timing + rules)",
                observed_at=now,
                raw_ref=None,
                sim=True,
            )
        )
    return out


def _summary(departure_at: datetime, shift: int, destination: str) -> str:
    when = departure_at.astimezone(UTC).strftime("%H:%MZ")
    shift_txt = "on time" if shift == 0 else f"{shift:+d} min"
    return f"depart {when} ({shift_txt}) to {destination}: every segment green"


def suggest(
    flight: Flight,
    now: datetime,
    evaluate: Evaluate,
    *,
    max_options: int = int(th.ALT_MAX_OPTIONS.value),
) -> AlternativesResponse:
    """Up to `max_options` (<= 2) candidates whose evaluated status is green. Proposes only."""
    limit = max(0, min(max_options, int(th.ALT_MAX_OPTIONS.value)))
    if flight.state in ("airborne", "landed"):
        return AlternativesResponse(flight_id=flight.id, options=[], searched=0, note=DEPARTED_NOTE)
    options: list[AlternativeOption] = []
    facts: list[Fact] = []
    searched = 0
    for shift, dest, route_id in candidates(flight, now):
        if len(options) >= limit:
            break
        departure_at = flight.departure_at + timedelta(minutes=shift)
        candidate = flight.model_copy(
            update={"departure_at": departure_at, "destination": dest, "route_id": route_id}
        )
        searched += 1
        result = _safe_evaluate(evaluate, candidate)
        if result is None:
            continue
        alt_facts = _facts(flight, departure_at, dest, result, now)
        facts.extend(alt_facts)
        options.append(
            AlternativeOption(
                departure_at=departure_at,
                destination=dest,
                route_id=route_id,
                shift_min=shift,
                status=result.status,
                timings=list(result.timings),
                summary=_summary(departure_at, shift, dest),
                fact_ids=[f.id for f in alt_facts],
            )
        )
    note = None if options else NONE_PASS_NOTE
    return AlternativesResponse(
        flight_id=flight.id, options=options, searched=searched, note=note, facts=facts
    )
