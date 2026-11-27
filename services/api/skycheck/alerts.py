"""Alerts raised by a cycle (pure: nothing here reads a clock, a DB or the network).

`compute_alerts(previous, current, held)` returns the alerts this cycle's result warrants. The
worker's runtime persists them; ids are deterministic, so a repeated call (a retried cycle, two
instances) never creates a second copy.

- `hold_cleared`: a held flight now evaluates GREEN at all its ETAs. We use green (not yellow):
  yellow still needs the dispatcher's typed reason, so it is not "cleared". Created once per
  hold (the id carries the id of the decision that held it); the flight stays held until a
  human decides again (safety rule 6).
- `weather_change`: for a flight whose latest decision is an approval and that is airborne
  (held and undecided flights get none; nobody dispatched them), a segment the flight
  has NOT yet left (exit_at > now) is worse than in the previous cycle's evaluation.
- `feed_stale`: a feed turned stale since the previous cycle.

`fact_ids` point at facts that exist in `current.facts` / the flight's facts. Feed alerts have
no fact to cite (the feed status itself is the evidence), so their `fact_ids` is empty.
"""

from __future__ import annotations

from collections.abc import Mapping

from skycheck.contracts import Alert, CycleResult, FlightDetail, SegmentStatus

RANK = {"green": 0, "yellow": 1, "red": 2}


def _known_ids(current: CycleResult, detail: FlightDetail | None = None) -> set[str]:
    ids = {f.id for f in current.facts}
    if detail is not None:
        ids |= {f.id for f in detail.facts}
    return ids


def _hit_ids(status: SegmentStatus, known: set[str]) -> list[str]:
    return list(dict.fromkeys(i for h in status.hits for i in h.fact_ids if i in known))


def _prediction_ids(current: CycleResult, detail: FlightDetail) -> list[str]:
    segs = {t.segment_id for t in detail.flight.timings}
    return [
        f.id
        for f in current.facts
        if f.kind == "prediction" and any(f.id.startswith(f"F-PRED-{s}-") for s in segs)
    ]


def _hold_cleared(current: CycleResult, held: Mapping[str, str]) -> list[Alert]:
    out: list[Alert] = []
    for d in current.flights:
        fl = d.flight
        if fl.id not in held or fl.state == "landed":
            continue
        if fl.status != "green" or any(s.color != "green" for s in d.statuses_at_eta):
            continue
        known = _known_ids(current, d)
        ids = [i for i in _prediction_ids(current, d) if i in known]
        out.append(
            Alert(
                id=f"A-hold_cleared-{fl.id}-{held[fl.id]}",
                kind="hold_cleared",
                flight_id=fl.id,
                segment_id=None,
                message=(
                    f"{fl.id} (SIM) was held and is now GREEN on every segment at its ETAs. "
                    "It stays on hold until a dispatcher decides."
                ),
                fact_ids=ids,
                created_at=current.valid_at,
                sim=True,
            )
        )
    return out


def _weather_change(
    previous: CycleResult | None, current: CycleResult, decided: Mapping[str, str]
) -> list[Alert]:
    if previous is None:
        return []
    before = {d.flight.id: {s.segment_id: s for s in d.statuses_at_eta} for d in previous.flights}
    out: list[Alert] = []
    for d in current.flights:
        fl = d.flight
        old = before.get(fl.id)
        if fl.state != "airborne" or decided.get(fl.id) != "approved" or old is None:
            continue
        known = _known_ids(current, d)
        for t, st in zip(fl.timings, d.statuses_at_eta, strict=True):
            prev = old.get(t.segment_id)
            if t.exit_at <= current.valid_at or prev is None:
                continue  # already flown (or new): not the dispatcher's concern now
            if RANK[st.color] <= RANK[prev.color]:
                continue
            why = "; ".join(h.message for h in st.hits) or "no detail"
            out.append(
                Alert(
                    id=f"A-weather_change-{fl.id}-{t.segment_id}-{current.cycle_id}",
                    kind="weather_change",
                    flight_id=fl.id,
                    segment_id=t.segment_id,
                    message=(
                        f"{fl.id} (SIM): {t.segment_id} ahead changed from "
                        f"{prev.color.upper()} to {st.color.upper()} ({why})"
                    ),
                    fact_ids=_hit_ids(st, known),
                    created_at=current.valid_at,
                    sim=True,
                )
            )
    return out


def _feed_stale(previous: CycleResult | None, current: CycleResult) -> list[Alert]:
    was = {f.feed: f.stale for f in previous.feeds} if previous else {}
    return [
        Alert(
            id=f"A-feed_stale-{f.feed}-{current.cycle_id}",
            kind="feed_stale",
            flight_id=None,
            segment_id=None,
            message=(
                f"{f.feed} feed is stale"
                + (f" (last good data {f.age_s / 60:.0f} min old)" if f.age_s is not None else "")
                + (f": {f.error}" if f.error else "")
            ),
            fact_ids=[],
            created_at=current.valid_at,
            sim=False,
        )
        for f in current.feeds
        if f.stale and not was.get(f.feed, False)
    ]


def compute_alerts(
    previous: CycleResult | None,
    current: CycleResult,
    held: Mapping[str, str],
    decided: Mapping[str, str],
) -> list[Alert]:
    """`held` maps a held flight id to the id of the decision that held it; `decided` maps a
    flight id to its latest human decision state ("approved" / "held"). A flight missing from
    `decided` was never decided and raises no weather_change."""
    return [
        *_hold_cleared(current, held),
        *_weather_change(previous, current, decided),
        *_feed_stale(previous, current),
    ]
