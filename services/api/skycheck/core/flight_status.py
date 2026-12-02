"""A flight's color: the worst segment color at THIS flight's own segment ETAs (spec step 3).

Before M5 there is no forecast, so the only evidence for a future ETA is the current
cycle's observed segment status. That is used as-is (ADR 0008): a future ETA is never
greener than the segment is now (safety rule 3), `NO_PREDICTION` yellow stays, and a
segment with no status (or two) is red NO_DATA (rule 2).

M5 seam: pass `p_below_at(segment_id, valid_at) -> float | None`. A probability can only
raise the color (it is combined with `worst`); `None` adds nothing, because the segment
status already carries `NO_PREDICTION`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Literal

from skycheck.contracts import Color, Flight, FlightSegmentTiming, SegmentStatus, worst
from skycheck.core.rules import combine, prediction_hits
from skycheck.core.timing import arrival_at

PBelowAt = Callable[[str, datetime], float | None]
FlightState = Literal["scheduled", "approved", "held", "airborne", "landed"]


def index_statuses(statuses: Sequence[SegmentStatus]) -> dict[str, SegmentStatus | None]:
    """segment_id -> status; None when a segment appears twice (ambiguous = unknown)."""
    out: dict[str, SegmentStatus | None] = {}
    for st in statuses:
        out[st.segment_id] = None if st.segment_id in out else st
    return out


def segment_color_at(
    timing: FlightSegmentTiming,
    by_segment: Mapping[str, SegmentStatus | None],
    p_below_at: PBelowAt | None = None,
) -> Color:
    """Color of one segment over the time the flight is in it."""
    status = by_segment.get(timing.segment_id)
    if status is None:
        return "red"
    color: Color = status.color
    if p_below_at is not None:
        for at in (timing.enter_at, timing.exit_at):
            p = p_below_at(timing.segment_id, at)
            if p is not None:
                # An invalid p yields a red NO_DATA hit; a valid one may add yellow or red.
                _, hits = prediction_hits(p)
                color = worst(color, combine(hits))
    return color


def flight_color(
    timings: Sequence[FlightSegmentTiming],
    statuses: Sequence[SegmentStatus],
    p_below_at: PBelowAt | None = None,
) -> Color:
    """Worst color over every segment the flight crosses; no timings at all is red."""
    if not timings:
        return "red"
    by_segment = index_statuses(statuses)
    return worst(*(segment_color_at(t, by_segment, p_below_at) for t in timings))


def flight_state(
    previous: FlightState, timings: Sequence[FlightSegmentTiming], now: datetime
) -> FlightState:
    """scheduled/approved -> airborne after departure -> landed after the last exit.
    `held` stays held until the flight lands (the human decides, rule 6)."""
    if not timings:
        return previous
    if now >= arrival_at(timings):
        return "landed"
    if previous == "held":
        return previous
    if now >= timings[0].enter_at:
        return "airborne"
    return previous


def rederive(
    flight: Flight,
    statuses: Sequence[SegmentStatus],
    now: datetime,
    p_below_at: PBelowAt | None = None,
) -> Flight:
    """The flight with its color and state recomputed. Any failure makes it red; a flight
    is never dropped and never keeps a stale green."""
    try:
        return flight.model_copy(
            update={
                "status": flight_color(flight.timings, statuses, p_below_at),
                "state": flight_state(flight.state, flight.timings, now),
            }
        )
    except Exception:
        return flight.model_copy(update={"status": "red"})
