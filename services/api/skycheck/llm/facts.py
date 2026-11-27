"""Build the briefing's evidence from typed cycle results, never raw report prose.

The current ``CycleResult`` carries station observations, feed health and rule results.
It does not yet carry validated PIREPs, TAF/CWA polygons or traffic tracks: this module
does not invent their content. Their availability is represented by freshness facts.
Colors are copied from the rule engine; this module never assigns flight actions or
recomputes colors. Unknown evidence becomes an explicit ``NO_DATA`` fact, and unusable
observations are withheld. The checker remains responsible for rejecting a briefing.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import get_args

from skycheck.contracts import (
    CycleResult,
    Fact,
    FactKind,
    FeedName,
    FeedStatus,
    Flight,
    RuleHit,
    RuleId,
    SegmentInfo,
    SegmentStatus,
    StationObs,
)
from skycheck.core import thresholds as th
from skycheck.hashing import sha256_of

_STATION = re.compile(r"[A-Z][A-Z0-9]{3}\Z")
_SEGMENT = re.compile(r"[A-Z0-9]{3,4}-[A-Z0-9]{3,4}\Z")
_FLIGHT = re.compile(r"SIM-[A-Z0-9-]{1,32}\Z")
# Only METAR records currently enter through this builder. Restrict references to the
# ingest contract, rather than accepting arbitrary URL-like text as model input.
_RAW_REF = re.compile(r"metar:[A-Z][A-Z0-9]{3}:[0-9]{12}Z\Z")
_SOURCES = frozenset({th.FDOT_P3, th.FDOT_P26, th.SPEC, th.FAA_CONFIRM, th.TEAM})

# Descriptions are controlled templates. In particular RuleHit.message, observed text,
# raw_text, present_weather and FeedStatus.error must never be interpolated into a fact.
_RULES: dict[RuleId, tuple[str, str | None, str | None]] = {
    "VIS_LT_3": ("visibility is below the minimum", "visibility_mi", "mi"),
    "VIS_3_5": ("visibility is in the caution range", "visibility_mi", "mi"),
    "CEIL_LT_1000": ("ceiling is below the minimum", "ceiling_ft", "ft"),
    "CEIL_1000_3000": ("ceiling is in the caution range", "ceiling_ft", "ft"),
    "TS_WITHIN_20": ("has a thunderstorm proximity rule", "distance_mi", "mi"),
    "NO_DATA": ("data is missing or stale", None, None),
    "NO_PREDICTION": ("has no forecast model yet", None, None),
    "P_BELOW_GT_30": ("has an elevated below-limits probability", "p_below_limits", None),
    "P_BELOW_GT_60": ("has a high below-limits probability", "p_below_limits", None),
    "PIREP_MOD_PLUS": ("has a validated pilot-report hazard", None, None),
    "TRAFFIC_NEAR": ("has a nearby traffic rule", "distance_mi", "mi"),
    "TRAFFIC_IN_ZONE": ("has traffic inside the alert zone", "distance_mi", "mi"),
    "TRAFFIC_COVERAGE_GAP": ("has a gap in traffic coverage", None, None),
}


class FactBuildError(ValueError):
    """Input metadata is ambiguous or unsafe; do not send it to the briefing model."""


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise FactBuildError("fact timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _ident(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not pattern.fullmatch(value):
        raise FactBuildError(f"invalid {label} identifier")
    return value


def _number(value: float | str | None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _format_number(value: float) -> str:
    """Readable decimal text that round-trips to the supplied float without rounding.

    General formatting defaults to six significant digits, which can make our own
    facts fail the number checker. Decimal expands ``str``'s round-trip representation
    without changing its precision or requiring scientific-notation support downstream.
    """
    if not math.isfinite(value):
        raise FactBuildError("fact values must be finite")
    if value.is_integer():
        return str(int(value))
    return format(Decimal(str(value)), "f")


def _fact(
    kind: FactKind,
    text: str,
    values: dict[str, float | str],
    *,
    at: datetime,
    source: str,
    raw_ref: str | None = None,
    sim: bool = False,
) -> Fact:
    if raw_ref is not None and not _RAW_REF.fullmatch(raw_ref):
        raise FactBuildError("invalid raw record reference")
    if any(isinstance(value, float) and not math.isfinite(value) for value in values.values()):
        raise FactBuildError("fact values must be finite")
    at = _utc(at)
    evidence = Fact(
        id="",
        kind=kind,
        text=text,
        values={**values, "observed_at_utc": at.isoformat()},
        source=source,
        observed_at=at,
        raw_ref=raw_ref,
        sim=sim,
    )
    return evidence.model_copy(update={"id": f"F-{kind.upper()}-{sha256_of(evidence)}"})


def _age(at: datetime, observed_at: datetime | None, recorded_age: float | None) -> float | None:
    if observed_at is None:
        return None
    age = (_utc(at) - _utc(observed_at)).total_seconds()
    if age < -th.FUTURE_AGE_TOLERANCE_S:
        return None
    if recorded_age is not None:
        if not math.isfinite(recorded_age) or recorded_age < -th.FUTURE_AGE_TOLERANCE_S:
            return None
        age = max(age, recorded_age)
    return max(0.0, age)


def _feed_available(feed: FeedStatus | None, at: datetime) -> bool:
    if feed is None or not feed.ok or feed.stale:
        return False
    age = _age(at, feed.last_success_at, feed.age_s)
    return age is not None and age <= th.feed_max_age_s(feed.feed)


def _feed_fact(name: FeedName, feed: FeedStatus | None, at: datetime) -> Fact:
    available = _feed_available(feed, at)
    values: dict[str, float | str] = {
        "feed": name,
        "data_state": "available" if available else "unavailable",
    }
    if not available:
        values["rule_id"] = "NO_DATA"
    if feed is not None:
        age = _age(at, feed.last_success_at, feed.age_s)
        if age is not None:
            values["age_s"] = age
        if feed.last_success_at is not None:
            values["last_success_at_utc"] = _utc(feed.last_success_at).isoformat()
    state = "available" if available else "unavailable (NO_DATA)"
    return _fact(
        "freshness", f"The {name} feed is {state}.", values, at=at, source="SkyCheck feed monitor"
    )


def _station_facts(
    icao: str, obs: StationObs | None, *, at: datetime, metar_available: bool
) -> list[Fact]:
    _ident(icao, _STATION, "station")
    age = _age(at, obs.observed_at, obs.age_s) if obs is not None else None
    visibility = _number(obs.visibility_mi) if obs is not None else None
    ceiling = _number(obs.ceiling_ft) if obs is not None else None
    available = (
        obs is not None
        and not obs.missing
        and metar_available
        and obs.sky_reported
        and visibility is not None
        and visibility >= 0
        and (obs.ceiling_ft is None or (ceiling is not None and ceiling >= 0))
        and age is not None
        and age <= th.METAR_MAX_AGE.value * 60
    )
    source = f"METAR {icao}"
    raw_ref = obs.raw_ref if obs is not None else None
    if raw_ref is not None and not raw_ref.startswith(f"metar:{icao}:"):
        raise FactBuildError("raw record station does not match observation")
    if not available:
        values: dict[str, float | str] = {
            "station_icao": icao,
            "rule_id": "NO_DATA",
            "data_state": "unavailable",
        }
        if age is not None:
            values["age_s"] = age
        if obs is not None and obs.observed_at is not None:
            values["last_observed_at_utc"] = _utc(obs.observed_at).isoformat()
        return [
            _fact(
                "freshness",
                f"{icao} METAR is missing or stale (NO_DATA).",
                values,
                at=at,
                source=source,
                raw_ref=raw_ref,
            )
        ]
    assert obs is not None and obs.observed_at is not None and visibility is not None
    assert age is not None
    common: dict[str, float | str] = {"station_icao": icao, "age_s": age}
    facts = [
        _fact(
            "metar",
            f"{icao} visibility is {_format_number(visibility)} mi.",
            {**common, "visibility_mi": visibility},
            at=obs.observed_at,
            source=source,
            raw_ref=raw_ref,
        )
    ]
    if ceiling is None:
        facts.append(
            _fact(
                "metar",
                f"{icao} has no reported ceiling.",
                {**common, "sky_condition": "no_ceiling_reported"},
                at=obs.observed_at,
                source=source,
                raw_ref=raw_ref,
            )
        )
    else:
        facts.append(
            _fact(
                "metar",
                f"{icao} ceiling is {_format_number(ceiling)} ft.",
                {**common, "ceiling_ft": ceiling},
                at=obs.observed_at,
                source=source,
                raw_ref=raw_ref,
            )
        )
    return facts


def _rule_facts(status: SegmentStatus, hit: RuleHit) -> list[Fact]:
    description, metric, unit = _RULES[hit.rule_id]
    source = hit.threshold_source if hit.threshold_source in _SOURCES else "SkyCheck rule engine"
    values: dict[str, float | str] = {
        "segment_id": status.segment_id,
        "rule_id": hit.rule_id,
        "color": hit.color,
    }
    if hit.rule_id == "NO_DATA":
        values["data_state"] = "unavailable"
    facts = [
        _fact(
            "rule",
            f"Segment {status.segment_id} {description}.",
            values,
            at=status.valid_at,
            source=source,
        )
    ]
    # Only typed numeric rule values with known units may become prose. Arbitrary
    # strings such as PIREP text, error messages and model-generated causes are omitted.
    if metric is not None:
        for label, value in (("observed", hit.observed), ("threshold", hit.threshold)):
            number = _number(value)
            if number is None or number < 0:
                continue
            measurement = metric.removesuffix("_mi").removesuffix("_ft").replace("_", " ")
            suffix = f" {unit}" if unit is not None else ""
            facts.append(
                _fact(
                    "rule",
                    f"Segment {status.segment_id} {measurement} {label} is "
                    f"{_format_number(number)}{suffix}.",
                    {**values, f"{label}_{metric}": number},
                    at=status.valid_at,
                    source=source,
                )
            )
    return facts


def _segment_facts(info: SegmentInfo, status: SegmentStatus | None, at: datetime) -> list[Fact]:
    seg = _ident(info.segment_id, _SEGMENT, "segment")
    values: dict[str, float | str] = {"segment_id": seg}
    facts: list[Fact] = []
    if info.borrowed_station:
        facts.append(
            _fact(
                "rule",
                f"Segment {seg} uses borrowed weather stations.",
                {**values, "station_icaos": ",".join(sorted(set(info.stations)))},
                at=at,
                source="SkyCheck corridor configuration",
            )
        )
    if status is None:
        facts.append(
            _fact(
                "rule",
                f"Segment {seg} status is unavailable (NO_DATA).",
                {**values, "rule_id": "NO_DATA", "data_state": "unavailable"},
                at=at,
                source="SkyCheck rule engine",
            )
        )
        return facts
    if set(status.stations) != set(info.stations):
        raise FactBuildError("segment station assignments disagree")
    if not set(status.missing_stations) <= set(status.stations):
        raise FactBuildError("missing station is not assigned to segment")
    facts.append(
        _fact(
            "rule",
            f"Segment {seg} status is {status.color}.",
            {**values, "color": status.color, "valid_at_utc": _utc(status.valid_at).isoformat()},
            at=status.valid_at,
            source="SkyCheck rule engine",
        )
    )
    for hit in status.hits:
        facts.extend(_rule_facts(status, hit))
    if status.missing_stations and not any(h.rule_id == "NO_DATA" for h in status.hits):
        facts.append(
            _fact(
                "rule",
                f"Segment {seg} data is missing or stale.",
                {**values, "rule_id": "NO_DATA", "data_state": "unavailable"},
                at=status.valid_at,
                source="SkyCheck rule engine",
            )
        )
    probability = status.p_below_limits
    if probability is None:
        if not any(h.rule_id == "NO_PREDICTION" for h in status.hits):
            facts.append(
                _fact(
                    "prediction",
                    f"Segment {seg} has no forecast model yet.",
                    {**values, "rule_id": "NO_PREDICTION"},
                    at=status.valid_at,
                    source="SkyCheck weather prediction",
                )
            )
    else:
        if not math.isfinite(probability) or not 0 <= probability <= 1:
            raise FactBuildError("prediction probability must be finite and in [0, 1]")
        facts.append(
            _fact(
                "prediction",
                f"Segment {seg} below-limits probability is {_format_number(probability)}.",
                {**values, "p_below_limits": probability},
                at=status.valid_at,
                source="SkyCheck weather prediction",
            )
        )
    return facts


def _flight_facts(flight: Flight, at: datetime) -> list[Fact]:
    ident = _ident(flight.id, _FLIGHT, "flight")
    _ident(flight.route_id, _SEGMENT, "route")
    values: dict[str, float | str] = {"flight_id": ident, "route_id": flight.route_id}
    facts = [
        _fact(
            "rule",
            f"SIM flight {ident} status is {flight.status}.",
            {**values, "color": flight.status},
            at=at,
            source="SkyCheck simulated flight schedule",
            sim=True,
        ),
        _fact(
            "timing",
            f"SIM flight {ident} cruise speed is {_format_number(flight.cruise_mph)} mph.",
            {**values, "cruise_mph": flight.cruise_mph},
            at=at,
            source="SkyCheck simulated flight schedule",
            sim=True,
        ),
        _fact(
            "timing",
            f"SIM flight {ident} cruise altitude is {flight.cruise_alt_ft} ft.",
            {**values, "cruise_alt_ft": float(flight.cruise_alt_ft)},
            at=at,
            source="SkyCheck simulated flight schedule",
            sim=True,
        ),
    ]
    departure = _utc(flight.departure_at)
    facts.append(
        _fact(
            "timing",
            f"SIM flight {ident} departure time is {departure:%H:%M} UTC.",
            {**values, "departure_at_utc": departure.isoformat()},
            at=at,
            source="SkyCheck simulated flight schedule",
            sim=True,
        )
    )
    for timing in flight.timings:
        seg = _ident(timing.segment_id, _SEGMENT, "segment")
        enter, exit_at = _utc(timing.enter_at), _utc(timing.exit_at)
        if exit_at < enter:
            raise FactBuildError("segment exit precedes entry")
        for label, value in (("entry", enter), ("exit", exit_at)):
            facts.append(
                _fact(
                    "timing",
                    f"SIM flight {ident} segment {seg} {label} time is {value:%H:%M} UTC.",
                    {**values, "segment_id": seg, f"{label}_at_utc": value.isoformat()},
                    at=at,
                    source="SkyCheck simulated flight timing",
                    sim=True,
                )
            )
    return facts


def _unique[T](items: list[T], key: str) -> dict[str, T]:
    result: dict[str, T] = {}
    for item in items:
        ident = str(getattr(item, key))
        if ident in result and result[ident] != item:
            raise FactBuildError(f"conflicting duplicate {key}")
        result[ident] = item
    return result


def build_facts(cycle: CycleResult, *, flight: Flight | None = None) -> list[Fact]:
    """Return stable, deduplicated evidence; no network, wall clock or model calls.

    When ``flight`` is supplied, station and segment evidence is scoped to that
    flight's timed route; unrelated route outages do not contaminate its briefing.
    Cycle-level feed health is always included. A flight without timings fails closed.

    ``cycle`` must already be aged for the requesting reader. Staleness is checked
    against ``cycle.valid_at``; a reader of a stored cycle must first apply the API's
    replay-aware wall-clock re-aging. ``replay`` means recorded real weather, so those
    facts retain ``sim=False``. Facts concerning the generated flight are ``sim=True``.
    """
    at = _utc(cycle.valid_at)
    feeds = _unique(cycle.feeds, "feed")
    segments = _unique(cycle.segments, "segment_id")
    if flight is not None:
        if not flight.timings:
            raise FactBuildError("flight requires segment timings to scope its evidence")
        timed_segments = {timing.segment_id for timing in flight.timings}
        if timed_segments - set(segments):
            raise FactBuildError("flight timing has no configured segment")
        segments = {ident: info for ident, info in segments.items() if ident in timed_segments}
    assigned = {station for segment in segments.values() for station in segment.stations}
    stations = _unique([obs for obs in cycle.stations if obs.icao in assigned], "icao")
    statuses = _unique(
        [status for status in cycle.statuses if flight is None or status.segment_id in segments],
        "segment_id",
    )
    if set(statuses) - set(segments):
        raise FactBuildError("status has no configured segment")
    facts = [_feed_fact(name, feeds.get(name), at) for name in get_args(FeedName)]
    for icao in sorted(assigned):
        facts.extend(
            _station_facts(
                icao,
                stations.get(icao),
                at=at,
                metar_available=_feed_available(feeds.get("metar"), at),
            )
        )
    for ident, segment in sorted(segments.items()):
        facts.extend(_segment_facts(segment, statuses.get(ident), at))
    if flight is not None:
        facts.extend(_flight_facts(flight, at))
    return sorted({fact.id: fact for fact in facts}.values(), key=lambda fact: fact.id)
