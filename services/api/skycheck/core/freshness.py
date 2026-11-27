"""Freshness: decides when station data is too old or incomplete to use (safety rule 2).

The ingest layer only reports a station as absent or disabled (`StationObs.missing`). Whether
an observation is *usable* is decided here, in replay time at the cycle: the age is
`valid_at - observed_at` (ADR 0002), never the wall clock.

Pure and deterministic: no network, no clock.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from skycheck.contracts import RuleHit, StationObs
from skycheck.core import fact_ids
from skycheck.core.thresholds import FEED_FETCH_MAX_AGE, FUTURE_AGE_TOLERANCE_S, METAR_MAX_AGE

_MAX_AGE = timedelta(minutes=METAR_MAX_AGE.value)
_FUTURE_TOL = timedelta(seconds=FUTURE_AGE_TOLERANCE_S)


@dataclass(frozen=True)
class StationCheck:
    icao: str
    ok: bool
    reason: str | None  # None when ok


def _age(obs: StationObs, valid_at: datetime) -> tuple[timedelta | None, str | None]:
    """(age, problem). problem is set when the time is unusable."""
    if obs.observed_at is None:
        return None, "METAR time missing"
    try:
        age = valid_at - obs.observed_at
    except TypeError:  # naive vs aware datetime: unknown, so not usable
        return None, "METAR time unreadable"
    if age < -_FUTURE_TOL:
        return age, "METAR time is in the future (clock skew)"
    if age > _MAX_AGE:
        minutes = math.ceil(age.total_seconds() / 60)
        limit = f"{METAR_MAX_AGE.value:g}"
        return age, f"METAR {minutes} min old (limit {limit} min)"
    return age, None


def is_recent(obs: StationObs | None, valid_at: datetime) -> bool:
    """Present and within METAR_MAX_AGE (fields not checked). Used for neighbour TS reports."""
    if obs is None or obs.missing:
        return False
    _, problem = _age(obs, valid_at)
    return problem is None


def check_station(obs: StationObs | None, valid_at: datetime) -> StationCheck:
    """Is this station's latest METAR usable at `valid_at`?

    Not usable: no observation, flagged missing, no/odd time, older than METAR_MAX_AGE
    (exactly the limit is still fresh), further in the future than FUTURE_AGE_TOLERANCE,
    visibility missing/invalid, or sky condition not reported. CLR/SKC is a reported sky
    (`sky_reported=True`, `ceiling_ft=None`) and is fine.
    """
    if obs is None:
        return StationCheck("?", False, "no METAR")
    icao = obs.icao
    if obs.missing:
        return StationCheck(icao, False, "no METAR")
    _, problem = _age(obs, valid_at)
    if problem:
        return StationCheck(icao, False, problem)
    vis = obs.visibility_mi
    if vis is None:
        return StationCheck(icao, False, "visibility missing")
    if not math.isfinite(vis) or vis < 0:
        return StationCheck(icao, False, "visibility invalid")
    if not obs.sky_reported:
        return StationCheck(icao, False, "sky condition missing")
    if obs.ceiling_ft is not None and obs.ceiling_ft < 0:
        return StationCheck(icao, False, "ceiling invalid")
    return StationCheck(icao, True, None)


def _no_data(
    subject: str, message: str, observed: str, valid_at: datetime, *, feed: bool = False
) -> RuleHit:
    # A station is judged against the 90-min METAR age; a failed feed has no age cut-off.
    th = FEED_FETCH_MAX_AGE if feed else METAR_MAX_AGE
    return RuleHit(
        rule_id="NO_DATA",
        color="red",
        message=message,
        observed=observed,
        threshold=None if feed else th.value,
        threshold_source=th.source,
        fact_ids=[fact_ids.freshness(subject, valid_at)],
    )


def no_data_hits(
    segment_id: str,
    stations: list[str],
    obs_by_icao: Mapping[str, StationObs],
    valid_at: datetime,
    failed_feeds: Iterable[str] = (),
) -> tuple[list[RuleHit], list[str]]:
    """Red NO_DATA hits for every unusable assigned station and every failed feed.

    Returns (hits, missing_stations); missing_stations is sorted and a subset of `stations`.
    If the "metar" feed failed, every station is missing.
    """
    del segment_id  # part of the interface; ids are per station/feed
    feeds = sorted({str(f) for f in failed_feeds})
    metar_down = "metar" in feeds
    hits: list[RuleHit] = []
    missing: set[str] = set()
    for icao in sorted(set(stations)):
        if metar_down:
            reason: str | None = "metar feed failed"
        else:
            obs = obs_by_icao.get(icao)
            if obs is not None and obs.icao != icao:
                reason = f"METAR filed under {obs.icao}"
            else:
                chk = check_station(obs, valid_at)
                reason = None if chk.ok else chk.reason
        if reason is not None:
            missing.add(icao)
            hits.append(_no_data(icao, f"no data from {icao}: {reason}", reason, valid_at))
    for feed in feeds:
        hits.append(_no_data(feed, f"feed {feed} failed", "feed failed", valid_at, feed=True))
    return hits, sorted(missing)
