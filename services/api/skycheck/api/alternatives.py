"""Evaluator behind "Suggest alternative" (M9): timing + rules for a candidate flight.

`core.alternatives.suggest` asks this module, for each candidate (shifted departure and/or the
alternate destination), "what status would this flight have?". The answer is code-decided
(rule 1) and built only from the latest (re-aged) CycleResult, because the API never calls a
feed (AGENTS.md section 11) and Cloud Run keeps no state:

* timing: `core.timing.segment_timings` over the route's segments in flight order (the ORL-SPC
  alternate destination TIX flies MCO-TIX instead of MCO-MLB);
* weather, feeds, freshness, prediction: the cycle's own statuses at now and at +60/+120/+180
  min (`CycleResult.statuses` + `horizons`, produced by `cycle.status_at_eta`). A segment flown
  between two samples takes the WORST status of every sample from the one at or before its entry
  to the one at or after its exit, so the answer is never greener than the cycle's would be at
  an in-between time. A segment that ends after the last sample is unknown -> red (the model
  has no prediction that far out anyway: green needs a prediction, rule 2);
* traffic: `core.conflict.check_conflicts` re-run for the candidate's own timings against the
  cycle's observed tracks, exactly as the cycle does for a scheduled flight.

Anything that goes wrong raises; `core.alternatives` counts a raising evaluator as red, so a
failure can never become a green option. Nothing here writes a decision or changes a flight.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from skycheck.config import get_settings
from skycheck.contracts import (
    Color,
    CycleResult,
    Flight,
    FlightSegmentTiming,
    SegmentStatus,
    worst,
)
from skycheck.core import conflict
from skycheck.core.timing import segment_timings
from skycheck.cycle import HORIZON_OFFSETS_MIN, load_entry_exit, load_segment_lines
from skycheck.ingest.traffic import Predictor, trajectory_predictor
from skycheck.sim.schedule import Corridor, load_corridor

LOG = logging.getLogger(__name__)

# (route, alternate destination) -> (segment replaced, segment flown instead)
ALTERNATE_SEGMENT: dict[tuple[str, str], tuple[str, str]] = {
    ("ORL-SPC", "TIX"): ("MCO-MLB", "MCO-TIX"),
}


def route_segments(corridor: Corridor, flight: Flight) -> list[str]:
    """Segment ids in the candidate's flight order (alternate destination applied)."""
    route = corridor.routes[flight.route_id]
    ids = list(route.segments)
    swap = ALTERNATE_SEGMENT.get((flight.route_id, flight.destination))
    if swap is not None:
        ids = [swap[1] if s == swap[0] else s for s in ids]
    if flight.origin != flight.route_id.split("-", 1)[0]:
        ids.reverse()
    return ids


@dataclass
class _Context:
    corridor: Corridor
    lines: dict[str, list[tuple[float, float]]]
    entry_exit: dict[str, tuple[float, float]]
    predictor: Predictor | None


class AlternativeEvaluator:
    """Callable `Flight -> Flight` (the `core.alternatives.Evaluate` shape) for one CycleResult."""

    def __init__(self, result: CycleResult, data_dir: Path) -> None:
        self._res = result
        self._data_dir = data_dir
        samples: list[tuple[datetime, dict[str, SegmentStatus]]] = [
            (result.valid_at, {s.segment_id: s for s in result.statuses})
        ]
        for h in sorted(result.horizons, key=lambda x: x.offset_min):
            samples.append((h.valid_at, {s.segment_id: s for s in h.statuses}))
        self._samples = samples
        self._ctx: _Context | None = None

    def _weather_color(self, segment_id: str, enter_at: datetime, exit_at: datetime) -> Color:
        times = [t for t, _ in self._samples]
        if (
            len(times) < len(HORIZON_OFFSETS_MIN) + 1
        ):  # the cycle did not produce its +60/+120/+180 horizons
            raise RuntimeError("no horizon statuses in the latest cycle")
        if exit_at > times[-1]:
            raise RuntimeError("segment ends beyond the model's 180 min horizon")
        entry = max(enter_at, times[0])
        lo = max(i for i, t in enumerate(times) if t <= entry)
        hi = min(i for i, t in enumerate(times) if t >= exit_at)
        colors: list[Color] = []
        for _, by_segment in self._samples[lo : max(lo, hi) + 1]:
            status = by_segment.get(segment_id)
            if status is None:
                raise RuntimeError(f"no status for {segment_id} at a horizon sample")
            colors.append(status.color)
        return worst(*colors)

    def _context(self) -> _Context:
        """Corridor, segment lines and the trajectory predictor: loaded once per evaluator."""
        if self._ctx is None:
            self._ctx = _Context(
                corridor=load_corridor(self._data_dir),
                lines=load_segment_lines(self._data_dir),
                entry_exit=load_entry_exit(self._data_dir),
                predictor=trajectory_predictor(get_settings().trajectory_model_path),
            )
        return self._ctx

    def _run(self, candidate: Flight, *, strict: bool) -> tuple[Flight, dict[str, Color]]:
        """Timing + rules for the candidate. ``strict``: raise on any failure (suggest counts a
        raise as red). Not strict: a segment that cannot be judged is red (never extrapolated,
        never green by accident), for callers that must still show what happened."""
        ctx = self._context()
        ids = route_segments(ctx.corridor, candidate)
        timings: list[FlightSegmentTiming] = segment_timings(
            [(s, ctx.corridor.segment_length_mi[s]) for s in ids],
            candidate.departure_at,
            candidate.cruise_mph,
        )
        provisional = candidate.model_copy(
            update={"timings": timings, "status": "red", "state": "scheduled"}
        )
        now = self._res.valid_at
        conflicts: list[conflict.Conflict] = []
        traffic_error = False
        try:
            conflicts = conflict.check_conflicts(
                [t for t in self._res.traffic if not t.sim],
                [provisional],
                ctx.lines,
                ctx.entry_exit,
                now,
                learned=ctx.predictor,
            )
        except Exception:
            if strict:
                raise
            LOG.exception("what-if traffic check failed; judged red")
            traffic_error = True
        by_segment: dict[str, Color] = {}
        for t in timings:
            colors: list[Color] = ["red"] if traffic_error else []
            try:
                colors.append(self._weather_color(t.segment_id, t.enter_at, t.exit_at))
            except Exception:
                if strict:
                    raise
                colors.append("red")
            colors.extend(h.color for h in conflict.traffic_hits(conflicts, t.segment_id, now))
            by_segment[t.segment_id] = worst(*colors)
        status: Color = worst(*by_segment.values()) if by_segment else "red"
        return (
            candidate.model_copy(update={"timings": timings, "status": status}),
            by_segment,
        )

    def detail(self, candidate: Flight) -> tuple[Flight, dict[str, Color]]:
        """Strict: the candidate with its own timings and worst status, and each segment's
        color. Raises on anything that cannot be judged."""
        return self._run(candidate, strict=True)

    def __call__(self, candidate: Flight) -> Flight:
        return self._run(candidate, strict=True)[0]

    def with_segments(self, candidate: Flight) -> tuple[Flight, dict[str, Color]]:
        """Like ``__call__`` but never raises for a segment: what cannot be judged is red."""
        return self._run(candidate, strict=False)
