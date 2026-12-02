"""Pure M2 weather rules: independent evaluators followed by a severity reducer.

No I/O, LLM, model loading or wall clock. DATA supplies current observations,
freshness hits and explicitly checked hazard proximity. M5 supplies a probability;
an absent/failed prediction cannot produce green. This does not wire the worker.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from pydantic import ValidationError

from skycheck.contracts import Color, RuleHit, SegmentInfo, SegmentStatus, StationObs, worst
from skycheck.core import thresholds as th
from skycheck.hashing import canonical_json


def combine(hits: Iterable[RuleHit], *, base: Color = "green") -> Color:
    """Severity lattice: adding an AI/code hit can only preserve or raise severity."""
    return worst(base, *(hit.color for hit in hits))


def _utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("rule evaluation requires timezone-aware times")
    return at.astimezone(UTC)


def _numeric(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _no_data(message: str) -> RuleHit:
    return RuleHit(rule_id="NO_DATA", color="red", message=message, threshold_source=th.SPEC)


def _usable(obs: StationObs, *, at: datetime) -> bool:
    if obs.missing is not False or obs.sky_reported is not True:
        return False
    if not _numeric(obs.visibility_mi) or obs.visibility_mi < 0:  # type: ignore[operator]
        return False
    if obs.ceiling_ft is not None and (not _numeric(obs.ceiling_ft) or obs.ceiling_ft < 0):
        return False
    if not isinstance(obs.present_weather, list) or not all(
        isinstance(weather, str) for weather in obs.present_weather
    ):
        return False
    try:
        observed_at = _utc(obs.observed_at)  # type: ignore[arg-type]
    except ValueError:
        return False
    age = (at - observed_at).total_seconds()
    if age < -th.FUTURE_AGE_TOLERANCE_S:
        return False
    if obs.age_s is not None:
        if not _numeric(obs.age_s) or obs.age_s < -th.FUTURE_AGE_TOLERANCE_S:
            return False
        age = max(age, obs.age_s)
    return age <= th.METAR_MAX_AGE_S


def observation_hits(obs: StationObs) -> list[RuleHit]:
    """Threshold strategy for an observation already verified as usable."""
    hits: list[RuleHit] = []
    if obs.missing is not False or obs.sky_reported is not True:
        return [_no_data("observation or sky condition is unavailable")]
    visibility = obs.visibility_mi
    if visibility is None or not _numeric(visibility) or visibility < 0:
        return [_no_data("visibility is unavailable")]
    for metric, value, minimum, green, red_id, yellow_id in (
        ("visibility", visibility, th.VIS_MIN, th.VIS_GREEN, "VIS_LT_3", "VIS_3_5"),
        ("ceiling", obs.ceiling_ft, th.CEIL_MIN, th.CEIL_GREEN, "CEIL_LT_1000", "CEIL_1000_3000"),
    ):
        if value is None:
            continue  # reported CLR/SKC: no ceiling, never an invented infinite value
        if not _numeric(value) or value < 0:
            hits.append(_no_data(f"{metric} is unavailable"))
        elif value < minimum.value:
            hits.append(
                RuleHit(
                    rule_id=red_id,
                    color="red",
                    message=(
                        f"{obs.icao} {metric} {value} {minimum.unit}, "
                        f"minimum {minimum.value} {minimum.unit}"
                    ),
                    observed=value,
                    threshold=minimum.value,
                    threshold_source=minimum.source,
                )
            )
        elif value <= green.value:
            hits.append(
                RuleHit(
                    rule_id=yellow_id,
                    color="yellow",
                    message=(
                        f"{obs.icao} {metric} {value} {green.unit}, "
                        f"caution through {green.value} {green.unit}"
                    ),
                    observed=value,
                    threshold=green.value,
                    threshold_source=green.source,
                )
            )
    return hits


def prediction_hits(probability: float | None) -> tuple[float | None, list[RuleHit]]:
    """M5 seam: prediction is evidence, not an authority to lower observed severity."""
    hits: list[RuleHit] = []
    if probability is not None and (not _numeric(probability) or not 0 <= probability <= 1):
        hits.append(_no_data("weather prediction is invalid"))
        probability = None
    if probability is None:
        hits.append(
            RuleHit(
                rule_id="NO_PREDICTION",
                color="yellow",
                message="no forecast model yet",
                threshold_source=th.SPEC,
            )
        )
    else:
        for threshold, color, rule in (
            (th.P_BELOW_RED, "red", "P_BELOW_GT_60"),
            (th.P_BELOW_YELLOW, "yellow", "P_BELOW_GT_30"),
        ):
            if probability > threshold.value:
                hits.append(
                    RuleHit(
                        rule_id=rule,
                        color=color,
                        message=(
                            f"below-limits probability {probability}, threshold {threshold.value}"
                        ),
                        observed=probability,
                        threshold=threshold.value,
                        threshold_source=threshold.source,
                    )
                )
                break
    return probability, hits


def proximity_hits(distance_mi: float | None, *, checked: bool) -> list[RuleHit]:
    """Known empty hazard coverage differs from missing/failed hazard coverage."""
    if checked is not True:
        return [_no_data("weather hazard proximity has not been checked")]
    if distance_mi is None:
        return []
    if not _numeric(distance_mi) or distance_mi < 0:
        return [_no_data("weather hazard proximity is invalid")]
    if distance_mi <= th.TS_RADIUS.value + th.GEOMETRY_DISTANCE_TOLERANCE.value:
        return [
            RuleHit(
                rule_id="TS_WITHIN_20",
                color="red",
                message=(
                    f"thunderstorm distance {distance_mi} mi, alert radius {th.TS_RADIUS.value} mi "
                    f"(numerical tolerance {th.GEOMETRY_DISTANCE_TOLERANCE.value} mi, "
                    f"{th.GEOMETRY_DISTANCE_TOLERANCE.source})"
                ),
                observed=distance_mi,
                threshold=th.TS_RADIUS.value,
                threshold_source=th.TS_RADIUS.source,
            )
        ]
    return []


def _external_hits(hits: Sequence[RuleHit], *, freshness_only: bool) -> list[RuleHit]:
    """Validated upstream hits. Every valid hit is kept so its real reason stays visible;
    each kind of invalid evidence adds one generic red NO_DATA (fail closed)."""
    result: list[RuleHit] = []
    problems: dict[str, None] = {}
    for hit in hits:
        try:
            # JSON serialization maps NaN/Infinity to null. Preserve original
            # Python numbers so the explicit finite check cannot be bypassed.
            hit = RuleHit.model_validate(hit.model_dump(mode="python"))
        except (ValidationError, ValueError, TypeError, AttributeError):
            problems.setdefault("upstream rule evidence is invalid")
            continue
        if freshness_only and (hit.rule_id != "NO_DATA" or hit.color != "red"):
            problems.setdefault("upstream freshness evidence is invalid")
            continue
        if hit.rule_id == "NO_DATA" and hit.color != "red":
            problems.setdefault("upstream missing-data evidence is invalid")
            continue
        if any(
            isinstance(value, float) and not math.isfinite(value)
            for value in (hit.observed, hit.threshold)
        ):
            problems.setdefault("upstream rule evidence has an invalid number")
            continue
        if hit.color != "green":
            result.append(hit)  # a non-hazard cannot create a hit on a green segment
    result.extend(_no_data(message) for message in problems)
    return result


def evaluate_segment(
    segment: SegmentInfo,
    observations: Sequence[StationObs],
    *,
    valid_at: datetime,
    traffic_color: Color,
    p_below_limits: float | None = None,
    thunderstorm_distance_mi: float | None = None,
    hazards_checked: bool = False,
    freshness_hits: Sequence[RuleHit],
    additional_weather_hits: Sequence[RuleHit] = (),
    data_at: datetime | None = None,
) -> SegmentStatus:
    """Compose typed evidence into a status, with every unknown kept explicit.

    DATA owns feed/station freshness and passes red NO_DATA ``freshness_hits``.
    It is REQUIRED (pass ``()`` only when freshness was really judged clean): an
    omitted argument must never mean "every feed is fresh".
    This boundary independently checks assigned METARs so an omitted/failed
    adapter cannot fall through to green. ``hazards_checked=True`` certifies
    complete successful METAR/CWA processing, including empty products. G-AIRMET has
    no thunderstorm hazard; it is covered only by feed freshness (ADR 0007).
    A TS/VCTS in an assigned station's METAR is always red TS_WITHIN_20.
    Traffic is an explicit code-computed component, never assumed clear here.

    For M2 ``data_at`` defaults to ``valid_at``. Future ETA callers must supply
    current/replay cycle time as ``data_at``; forecast validity and data age are
    different clocks. ``additional_weather_hits`` are CODE-created results from
    validated AI evidence, never raw LLM choices.
    """
    valid_at = _utc(valid_at)
    data_at = _utc(data_at) if data_at is not None else valid_at
    segment = SegmentInfo.model_validate_json(segment.model_dump_json())
    if not re.fullmatch(r"[A-Z0-9]{3,4}-[A-Z0-9]{3,4}", segment.segment_id):
        raise ValueError("invalid segment identifier")
    if segment.segment_id.split("-") != sorted(segment.segment_id.split("-")):
        raise ValueError("segment identifiers must be alphabetical")
    assigned = sorted(set(segment.stations))
    if any(not re.fullmatch(r"[A-Z][A-Z0-9]{3}", station) for station in assigned):
        raise ValueError("invalid assigned station identifier")
    indexed: dict[str, StationObs] = {}
    conflicting: set[str] = set()
    for candidate in observations:
        if candidate.icao not in assigned:
            continue
        if candidate.icao in indexed and indexed[candidate.icao] != candidate:
            conflicting.add(candidate.icao)
        indexed[candidate.icao] = candidate
    weather = _external_hits(freshness_hits, freshness_only=True)
    missing: list[str] = []
    for station in assigned:
        obs = indexed.get(station)
        if obs is None or station in conflicting or not _usable(obs, at=data_at):
            missing.append(station)
            weather.append(_no_data(f"{station} METAR is missing, stale or incomplete"))
            continue
        weather.extend(observation_hits(obs))
        ts_codes = [code for code in obs.present_weather if "TS" in code.upper()]
        if ts_codes:
            # A station assigned to the segment reports TS/VCTS: the storm is at or near
            # the segment, so it is red whatever distance another product supplied.
            weather.append(
                RuleHit(
                    rule_id="TS_WITHIN_20",
                    color="red",
                    message=(
                        f"{station} reports thunderstorm ({' '.join(ts_codes)}), "
                        f"alert radius {th.TS_RADIUS.value} mi"
                    ),
                    observed=" ".join(ts_codes),
                    threshold=th.TS_RADIUS.value,
                    threshold_source=th.TS_RADIUS.source,
                )
            )
    # A station TS is already a known red TS_WITHIN_20 above, so no extra "missing
    # data" reason is added for it. Unchecked CWA/G-AIRMET coverage is still NO_DATA.
    weather.extend(proximity_hits(thunderstorm_distance_mi, checked=hazards_checked))
    probability, predicted = prediction_hits(p_below_limits)
    weather.extend(predicted)
    weather.extend(_external_hits(additional_weather_hits, freshness_only=False))
    weather = [value for _, value in sorted({canonical_json(hit): hit for hit in weather}.items())]
    weather_color = combine(weather)
    return SegmentStatus(
        segment_id=segment.segment_id,
        valid_at=valid_at,
        color=worst(weather_color, traffic_color),
        weather_color=weather_color,
        traffic_color=traffic_color,
        hits=weather,
        p_below_limits=probability,
        stations=assigned,
        missing_stations=missing,
        borrowed_station=segment.borrowed_station,
    )
