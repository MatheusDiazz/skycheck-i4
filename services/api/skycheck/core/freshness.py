"""Freshness: is the data behind a segment good enough to judge at all? (safety rule 2)

Pure and deterministic: no I/O, no wall clock. The caller passes `at`, the cycle's
replay (or live) time. The 90-min METAR rule is judged in replay time at the cycle,
never with the API's re-aging formula (ADR 0002).

Who decides what:
  - ingest (`ingest/obs.py`) decides **absent or disabled**: `StationObs.missing=True`
    when the feed failed, the station is not in the answer, or a switch disabled it.
  - this module decides **unusable**: missing, too old, from the future, or missing the
    visibility or sky-condition fields (`M` parses to `None`; CLR/SKC count as reported).

Every problem becomes a red `NO_DATA` hit. This module can only add red; it never
returns anything that could make a segment greener. `core/rules.py` combines these
hits with the weather rules and independently re-checks the stations as a backstop.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from skycheck.contracts import FeedName, FeedStatus, RuleHit, SegmentInfo, StationObs
from skycheck.core import thresholds as th

# Feeds whose failure or staleness makes EVERY segment's weather unknown, so red.
# Conservative on purpose (rule 2: "a feed fails" -> red). Traffic is judged separately
# as `traffic_color`; airspace is static committed GeoJSON and colors nothing.
WEATHER_FEEDS: tuple[FeedName, ...] = ("metar", "taf", "pirep", "cwa", "gairmet")

METAR_MAX_AGE_S = th.METAR_MAX_AGE.value * {"s": 1, "min": 60}[th.METAR_MAX_AGE.unit]


@dataclass(frozen=True)
class SegmentFreshness:
    """Freshness verdict for one segment: red NO_DATA hits and the stations behind them."""

    hits: tuple[RuleHit, ...]
    missing_stations: tuple[str, ...]  # assigned stations that are absent or unusable

    @property
    def ok(self) -> bool:
        return not self.hits


def _no_data(
    message: str,
    *,
    source: str,
    observed: float | str | None = None,
    threshold: float | str | None = None,
) -> RuleHit:
    return RuleHit(
        rule_id="NO_DATA",
        color="red",
        message=message,
        observed=observed,
        threshold=threshold,
        threshold_source=source,
    )


def _require_aware(at: datetime) -> None:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("freshness needs a timezone-aware `at`")


def station_hits(icao: str, obs: StationObs | None, *, at: datetime) -> list[RuleHit]:
    """Red NO_DATA hits for one station at time `at`; empty means the METAR is usable."""
    _require_aware(at)
    if obs is None or obs.missing:
        return [_no_data(f"no data from {icao}: no usable METAR", source=th.SPEC)]
    if obs.icao != icao:
        return [_no_data(f"no data from {icao}: observation is for {obs.icao}", source=th.SPEC)]
    if obs.observed_at is None or obs.observed_at.utcoffset() is None:
        return [_no_data(f"no data from {icao}: METAR has no valid time", source=th.SPEC)]

    hits: list[RuleHit] = []
    age_s = (at - obs.observed_at).total_seconds()
    if age_s < -th.FUTURE_AGE_TOLERANCE_S:
        hits.append(
            _no_data(
                f"{icao} METAR time is {-age_s:.0f} s in the future, "
                f"tolerance {th.FUTURE_AGE_TOLERANCE.value:g} s",
                source=th.FUTURE_AGE_TOLERANCE.source,
                observed=round(-age_s, 1),
                threshold=th.FUTURE_AGE_TOLERANCE.value,
            )
        )
    elif age_s > METAR_MAX_AGE_S:
        age_min = round(age_s / 60, 1)
        hits.append(
            _no_data(
                f"{icao} METAR is {age_min:g} min old, limit {th.METAR_MAX_AGE.value:g} min",
                source=th.METAR_MAX_AGE.source,
                observed=age_min,
                threshold=th.METAR_MAX_AGE.value,
            )
        )
    if obs.visibility_mi is None or not math.isfinite(obs.visibility_mi):
        hits.append(_no_data(f"{icao} METAR is missing visibility", source=th.SPEC))
    if not obs.sky_reported:
        hits.append(_no_data(f"{icao} METAR is missing sky condition", source=th.SPEC))
    return hits


def _feed_age_s(f: FeedStatus, *, at: datetime) -> float | None:
    """Age judged HERE from `last_success_at`; the upstream `age_s`/`stale` are never trusted
    to make a feed fresher. None = unknown or beyond the future tolerance (both stale)."""
    if f.last_success_at is None or f.last_success_at.utcoffset() is None:
        return None
    age = (at - f.last_success_at).total_seconds()
    if age < -th.FUTURE_AGE_TOLERANCE_S:
        return None
    if f.age_s is not None:
        if not math.isfinite(f.age_s):
            return None
        age = max(age, f.age_s)  # the older of the two wins
    return max(age, 0.0)


def feed_hits(
    feeds: Sequence[FeedStatus], *, at: datetime, required: Iterable[FeedName] = WEATHER_FEEDS
) -> list[RuleHit]:
    """Red NO_DATA for every required feed that failed, is stale, or is absent at `at`."""
    _require_aware(at)
    required = tuple(required)
    if not required:
        raise ValueError("feed_hits needs at least one required feed")
    by_name: dict[str, list[FeedStatus]] = {}
    for f in feeds:
        by_name.setdefault(f.feed, []).append(f)
    hits: list[RuleHit] = []
    for name in required:
        found = by_name.get(name, [])
        if len(found) != 1:
            why = "has no status" if not found else "has conflicting statuses"
            hits.append(_no_data(f"{name} feed {why}", source=th.SPEC))
            continue
        f = found[0]
        if not f.ok:
            hits.append(
                _no_data(f"{name} feed failed: {f.error or 'unknown error'}", source=th.SPEC)
            )
            continue
        limit = th.TRAFFIC_MAX_AGE if name == "traffic" else th.FEED_FETCH_MAX_AGE
        limit_s = th.feed_max_age_s(name)
        age_s = _feed_age_s(f, at=at)
        if age_s is None:
            hits.append(
                _no_data(f"{name} feed has no valid last-success time", source=limit.source)
            )
        elif f.stale or age_s > limit_s:
            age_min = round(age_s / 60, 1)
            hits.append(
                _no_data(
                    f"{name} feed is {age_min:g} min old, limit {limit_s / 60:g} min",
                    source=limit.source,
                    observed=age_min,
                    threshold=limit_s / 60,
                )
            )
    return hits


def segment_freshness(
    segment: SegmentInfo,
    stations: Sequence[StationObs],
    feeds: Sequence[FeedStatus],
    *,
    at: datetime,
    required_feeds: Iterable[FeedName] = WEATHER_FEEDS,
) -> SegmentFreshness:
    """All freshness problems for one segment. ONE bad station makes the whole segment red."""
    _require_aware(at)
    by_icao: dict[str, list[StationObs]] = {}
    for obs in stations:
        by_icao.setdefault(obs.icao, []).append(obs)

    hits = feed_hits(feeds, at=at, required=required_feeds)
    missing: list[str] = []
    for icao in dict.fromkeys(segment.stations):  # keep order, drop duplicates
        found = by_icao.get(icao, [])
        if len(found) > 1 and any(o != found[0] for o in found[1:]):
            station = [_no_data(f"no data from {icao}: conflicting observations", source=th.SPEC)]
        else:
            station = station_hits(icao, found[0] if found else None, at=at)
        if station:
            missing.append(icao)
            hits.extend(station)
    if not segment.stations:  # SegmentInfo forbids this; guard anyway (unknown = red)
        hits.append(_no_data(f"{segment.segment_id} has no assigned station", source=th.SPEC))
    return SegmentFreshness(hits=tuple(hits), missing_stations=tuple(missing))
