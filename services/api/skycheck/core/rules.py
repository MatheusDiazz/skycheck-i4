"""Segment colors: the ONLY place SkyCheck decides a color (safety rule 1).

Follows the README color table. Every number comes from `core/thresholds.py`. Pure and
deterministic: no network, no clock, no LLM.

Safety properties:
  - rule 2: an unusable assigned station or a failed feed is red NO_DATA; no prediction is at
    best yellow NO_PREDICTION; any exception in the pipeline is red NO_DATA, never green.
  - rule 3: `combine()` is max severity, so AI hits (`extra_hits`) can only raise a color.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from skycheck.contracts import Color, HazardArea, RuleHit, SegmentStatus, StationObs, worst
from skycheck.core import fact_ids, freshness, geo
from skycheck.core.thresholds import (
    CEIL_GREEN,
    CEIL_MIN,
    FEED_FETCH_MAX_AGE,
    P_BELOW_RED,
    P_BELOW_YELLOW,
    TS_AT_STATION_RADIUS,
    TS_RADIUS,
    VCTS_RADIUS,
    VIS_GREEN,
    VIS_MIN,
)


@dataclass(frozen=True)
class SegmentInputs:
    segment_id: str
    valid_at: datetime
    stations: list[str]
    borrowed_station: bool
    obs_by_icao: Mapping[str, StationObs]
    station_coords: Mapping[str, tuple[float, float]]  # icao -> (lat, lon)
    line: Sequence[tuple[float, float]]  # segment geometry, (lon, lat)
    hazards: Sequence[HazardArea] = ()
    failed_feeds: frozenset[str] = field(default_factory=frozenset)
    p_below_limits: float | None = None
    prediction_cause: str | None = None  # "thunderstorm" | "visibility" | "ceiling" (M5)
    extra_hits: Sequence[RuleHit] = ()  # AI hits: may only RAISE severity
    traffic_hits: Sequence[RuleHit] = ()  # traffic lane; empty -> traffic green


PIPELINE_ERROR = (
    "pipeline error"  # RuleHit.observed of the NO_DATA hit when a segment's pipeline threw
)


def combine(*colors: Color) -> Color:
    """Max severity. combine() of nothing is "green"; a green SegmentStatus still needs no
    hits and a prediction (enforced by the contract validator)."""
    return worst(*colors)


# ------------------------------------------------------------------ formatting
def _num(v: float) -> str:
    """1000 -> "1,000"; 2.5 -> "2.5"."""
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:g}"


def _is_ts(token: str) -> bool:
    return "TS" in token.upper()


def _is_vicinity(token: str) -> bool:
    return token.upper().lstrip("+-").startswith("VC")


# ------------------------------------------------------------------ station rules
def _station_hits(icao: str, obs: StationObs) -> list[RuleHit]:
    """Visibility, ceiling and on-station thunderstorm for a fresh, complete observation."""
    if obs.observed_at is None or obs.visibility_mi is None:  # freshness should have caught it
        raise ValueError(f"{icao}: incomplete observation reached the station rules")
    fid = [fact_ids.metar(icao, obs.observed_at)]
    hits: list[RuleHit] = []

    vis = obs.visibility_mi
    if vis < VIS_MIN.value:
        hits.append(
            RuleHit(
                rule_id="VIS_LT_3",
                color="red",
                message=f"visibility {_num(vis)} mi at {icao}, minimum {_num(VIS_MIN.value)} mi",
                observed=vis,
                threshold=VIS_MIN.value,
                threshold_source=VIS_MIN.source,
                fact_ids=fid,
            )
        )
    elif vis <= VIS_GREEN.value:
        hits.append(
            RuleHit(
                rule_id="VIS_3_5",
                color="yellow",
                message=(
                    f"visibility {_num(vis)} mi at {icao}, "
                    f"needs more than {_num(VIS_GREEN.value)} mi for green"
                ),
                observed=vis,
                threshold=VIS_GREEN.value,
                threshold_source=VIS_GREEN.source,
                fact_ids=fid,
            )
        )

    ceil = obs.ceiling_ft
    if ceil is not None:
        if ceil < CEIL_MIN.value:
            hits.append(
                RuleHit(
                    rule_id="CEIL_LT_1000",
                    color="red",
                    message=(
                        f"ceiling {_num(ceil)} ft at {icao}, minimum {_num(CEIL_MIN.value)} ft"
                    ),
                    observed=ceil,
                    threshold=CEIL_MIN.value,
                    threshold_source=CEIL_MIN.source,
                    fact_ids=fid,
                )
            )
        elif ceil <= CEIL_GREEN.value:
            hits.append(
                RuleHit(
                    rule_id="CEIL_1000_3000",
                    color="yellow",
                    message=(
                        f"ceiling {_num(ceil)} ft at {icao}, "
                        f"needs more than {_num(CEIL_GREEN.value)} ft for green"
                    ),
                    observed=ceil,
                    threshold=CEIL_GREEN.value,
                    threshold_source=CEIL_GREEN.source,
                    fact_ids=fid,
                )
            )

    for token in obs.present_weather:
        if _is_ts(token):
            where = "in the vicinity of" if _is_vicinity(token) else "at"
            hits.append(
                RuleHit(
                    rule_id="TS_WITHIN_20",
                    color="red",
                    message=f"thunderstorm {where} {icao} ({token})",
                    observed=token,
                    threshold=TS_RADIUS.value,
                    threshold_source=TS_RADIUS.source,
                    fact_ids=fid,
                )
            )
            break  # one TS hit per station is enough
    return hits


def _neighbour_ts_hits(inp: SegmentInputs) -> list[RuleHit]:
    """TS reported at a recent non-assigned station within TS_RADIUS of the segment line."""
    own = set(inp.stations)
    hits: list[RuleHit] = []
    for icao in sorted(inp.obs_by_icao):
        if icao in own:
            continue
        obs = inp.obs_by_icao[icao]
        if not freshness.is_recent(obs, inp.valid_at) or obs.observed_at is None:
            continue
        ts = [t for t in obs.present_weather if _is_ts(t)]
        if not ts or icao not in inp.station_coords:
            continue
        lat, lon = inp.station_coords[icao]
        dist = geo.point_to_polyline_mi(lat, lon, inp.line)
        token = ts[0]
        buffer = VCTS_RADIUS if _is_vicinity(token) else TS_AT_STATION_RADIUS
        limit = TS_RADIUS.value + buffer.value
        if dist <= limit:
            where = "in the vicinity of" if _is_vicinity(token) else "at"
            hits.append(
                RuleHit(
                    rule_id="TS_WITHIN_20",
                    color="red",
                    message=(
                        f"thunderstorm {where} {icao} ({token}), "
                        f"{_num(round(dist))} mi from the segment; the storm can be up to "
                        f"{_num(buffer.value)} mi from the station, so it may be within "
                        f"{_num(TS_RADIUS.value)} mi (counted up to {_num(limit)} mi)"
                    ),
                    observed=round(dist, 1),
                    threshold=limit,
                    threshold_source=buffer.source,
                    fact_ids=[fact_ids.metar(icao, obs.observed_at)],
                )
            )
    return hits


def _in_force(h: HazardArea, at: datetime) -> bool:
    """Half-open [valid_from, valid_to), the same as `ingest.hazards.in_force`."""
    if h.valid_from is not None and at < h.valid_from:
        return False
    return not (h.valid_to is not None and at >= h.valid_to)


def _hazard_hits(inp: SegmentInputs) -> list[RuleHit]:
    hits: list[RuleHit] = []
    for h in sorted(inp.hazards, key=lambda x: (x.feed, x.id)):
        # ADR 0006: only CWAs drive a colour; G-AIRMET (no thunderstorm product) is shown, not used.
        if h.feed == "gairmet" or not _in_force(h, inp.valid_at):
            continue
        dist = geo.polygon_distance_mi(h.geometry, inp.line)
        if dist <= TS_RADIUS.value:
            where = "over the segment" if dist == 0 else f"within {_num(TS_RADIUS.value)} mi"
            hits.append(
                RuleHit(
                    rule_id="TS_WITHIN_20",
                    color="red",
                    message=f"thunderstorm area {h.feed.upper()} {h.id} {where}",
                    observed=round(dist, 1),
                    threshold=TS_RADIUS.value,
                    threshold_source=TS_RADIUS.source,
                    fact_ids=[fact_ids.hazard(h.feed, h.id)],
                )
            )
    return hits


def prediction_pct(p: float) -> float:
    """The percent shown for probability `p`, never on the wrong side of a color limit.

    Whole percent normally; one decimal, rounded away from the nearest limit, when p is
    within one point of a limit, so a yellow hit never reads "30%, limit 30%".
    """
    x = p * 100
    for limit in (P_BELOW_YELLOW.value * 100, P_BELOW_RED.value * 100):
        if abs(x - limit) < 1:
            return math.ceil(x * 10) / 10 if x > limit else math.floor(x * 10) / 10
    return float(round(x))


def _prediction_hits(inp: SegmentInputs) -> list[RuleHit]:
    p = inp.p_below_limits
    fid = [fact_ids.prediction(inp.segment_id, inp.valid_at)]
    if p is None:
        return [
            RuleHit(
                rule_id="NO_PREDICTION",
                color="yellow",
                message="no forecast available (no model result, missing history or beyond 3 h)",
                observed=None,
                threshold=None,
                threshold_source=P_BELOW_YELLOW.source,
                fact_ids=fid,
            )
        ]
    if not (math.isfinite(p) and 0.0 <= p <= 1.0):
        raise ValueError(f"p_below_limits out of range: {p!r}")
    cause = f" ({inp.prediction_cause})" if inp.prediction_cause else ""
    pct = _num(prediction_pct(p))
    if p > P_BELOW_RED.value:
        return [
            RuleHit(
                rule_id="P_BELOW_GT_60",
                color="red",
                message=(
                    f"{pct}% chance of dropping below limits{cause}, "
                    f"limit {_num(round(P_BELOW_RED.value * 100))}%"
                ),
                observed=p,
                threshold=P_BELOW_RED.value,
                threshold_source=P_BELOW_RED.source,
                fact_ids=fid,
            )
        ]
    if p > P_BELOW_YELLOW.value:
        return [
            RuleHit(
                rule_id="P_BELOW_GT_30",
                color="yellow",
                message=(
                    f"{pct}% chance of dropping below limits{cause}, "
                    f"limit {_num(round(P_BELOW_YELLOW.value * 100))}%"
                ),
                observed=p,
                threshold=P_BELOW_YELLOW.value,
                threshold_source=P_BELOW_YELLOW.source,
                fact_ids=fid,
            )
        ]
    return []


def weather_hits(inp: SegmentInputs) -> list[RuleHit]:
    """Every weather RuleHit for the segment (code-decided; excludes extra/traffic hits)."""
    return _weather(inp)[0]


def _weather(inp: SegmentInputs) -> tuple[list[RuleHit], list[str]]:
    hits, missing = freshness.no_data_hits(
        inp.segment_id, list(inp.stations), inp.obs_by_icao, inp.valid_at, inp.failed_feeds
    )
    bad = set(missing)
    for icao in sorted(set(inp.stations)):
        if icao in bad:
            continue  # NO_DATA only; don't read a stale station's fields
        hits.extend(_station_hits(icao, inp.obs_by_icao[icao]))
    hits.extend(_neighbour_ts_hits(inp))
    hits.extend(_hazard_hits(inp))
    hits.extend(_prediction_hits(inp))
    return hits, missing


def _evaluate(inp: SegmentInputs) -> SegmentStatus:
    w_hits, missing = _weather(inp)
    # AI/extra hits may only RAISE severity (rule 3): a green extra hit carries nothing.
    extra = [h for h in inp.extra_hits if h.color != "green"]
    traffic = list(inp.traffic_hits)
    weather_color = combine(*(h.color for h in w_hits), *(h.color for h in extra))
    traffic_color = combine(*(h.color for h in traffic))
    hits = [*w_hits, *extra, *traffic]
    color = combine(weather_color, traffic_color, *(h.color for h in hits))
    return SegmentStatus(
        segment_id=inp.segment_id,
        valid_at=inp.valid_at,
        color=color,
        weather_color=weather_color,
        traffic_color=traffic_color,
        hits=hits,
        p_below_limits=inp.p_below_limits,
        stations=list(inp.stations),
        missing_stations=missing,
        borrowed_station=inp.borrowed_station,
    )


def _pipeline_error(inp: SegmentInputs, exc: BaseException) -> SegmentStatus:
    """Red NO_DATA for a segment whose pipeline threw (safety rule 2). Never green."""
    stations = sorted(set(inp.stations)) or ["NONE"]
    hits = [
        RuleHit(
            rule_id="NO_DATA",
            color="red",
            message=f"segment pipeline error: {type(exc).__name__}: {str(exc)[:120]}",
            observed=PIPELINE_ERROR,
            threshold=None,
            threshold_source=FEED_FETCH_MAX_AGE.source,
            fact_ids=[fact_ids.freshness(inp.segment_id, inp.valid_at)],
        ),
        RuleHit(
            rule_id="NO_PREDICTION",
            color="yellow",
            message="no forecast available (segment pipeline error)",
            threshold_source=P_BELOW_YELLOW.source,
            fact_ids=[fact_ids.prediction(inp.segment_id, inp.valid_at)],
        ),
    ]
    return SegmentStatus(
        segment_id=inp.segment_id,
        valid_at=inp.valid_at,
        color="red",
        weather_color="red",
        traffic_color="red",
        hits=hits,
        p_below_limits=None,
        stations=stations,
        missing_stations=stations,
        borrowed_station=bool(inp.borrowed_station),
    )


def evaluate_segment(inp: SegmentInputs) -> SegmentStatus:
    """The segment's SegmentStatus. Any exception yields red NO_DATA (never green)."""
    try:
        return _evaluate(inp)
    except Exception as exc:  # noqa: BLE001 - fail safe by design (safety rule 2)
        return _pipeline_error(inp, exc)
