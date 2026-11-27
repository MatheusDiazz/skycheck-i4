"""The 5-minute cycle (AGENTS.md §10). M2: collect, freshness, and colors from code.

`run_cycle` reads every feed through the Source, builds a `FeedStatus` per feed and a
`StationObs` for EVERY assigned station, parses CWA/G-AIRMET into `HazardArea`s, and hands each
segment to `core/rules.evaluate_segment`. Colors come ONLY from there (safety rule 1). A failure
is always explicit: a feed that raises or fails is `ok=False`, every station it feeds is
`missing`, and a failed weather feed puts every segment in `failed_feeds` (rule 2: red NO_DATA).

Two different "missing" meanings, kept apart on purpose:
- ingest (`FeedResult.missing_stations`, `StationObs.missing`): the station is ABSENT from the
  answer, or was disabled, or its record is unreadable;
- freshness (METAR older than 90 min, visibility/sky missing or `M`) is decided in
  `core/freshness.py` at the cycle's replay time, never here (ADR 0002).

If the rules module cannot be loaded, or one segment's evaluation raises, that segment is served
red NO_DATA. A segment is never omitted, and never green by accident.

    uv run python -m skycheck.cycle --once     # one local cycle, written to the CycleStore
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args

from skycheck.clock import Clock
from skycheck.config import Settings, get_settings
from skycheck.contracts import (
    CycleResult,
    CycleSummary,
    Fact,
    FeedName,
    FeedStatus,
    Flight,
    FlightDetail,
    HazardArea,
    HorizonStatuses,
    RawRecordOut,
    RuleHit,
    SegmentInfo,
    SegmentStatus,
    StationObs,
    TrackPoint,
    TrafficTrack,
    worst,
)
from skycheck.core import conflict, fact_ids
from skycheck.core import thresholds as th
from skycheck.forecast import (
    NO_FORECAST,
    Forecast,
    Forecaster,
    history_from_metars,
    load_weather_model,
)
from skycheck.ingest.facts_basic import build_facts, dangling_fact_ids
from skycheck.ingest.hazards import in_force, parse_hazards
from skycheck.ingest.obs import latest_obs, missing_obs
from skycheck.ingest.pirep_layer import STAGED_ID, PirepLayer, staged_record
from skycheck.ingest.pirep_layer import assess as assess_pirep_layer
from skycheck.ingest.source import FeedResult, RawRecord, Source, TrafficHistory
from skycheck.ingest.traffic import (
    Predictor,
    build_tracks,
    traffic_label,
    trajectory_predictor,
)
from skycheck.llm.pireps import Reader
from skycheck.sim.schedule import PlannedFlight, build_schedule, load_corridor, sim_day

LOG = logging.getLogger(__name__)

FEEDS: tuple[FeedName, ...] = get_args(FeedName)
# Feeds the weather COLOR is computed from. If one fails, every segment is red NO_DATA
# (rule 2). TAF and G-AIRMET feed no color rule (G-AIRMET has no thunderstorm product;
# TAF only informs the model, whose failure is NO_PREDICTION), so their outages show in the
# top bar but don't blank the corridor. ADR 0006. Add a feed here the moment a rule reads it.
WEATHER_FEEDS: tuple[FeedName, ...] = ("metar", "pirep", "cwa")


def load_segments(data_dir: Path) -> list[SegmentInfo]:
    """Segments and their assigned stations, from data/corridor/stations.json."""
    doc = json.loads((data_dir / "corridor" / "stations.json").read_text())
    return [
        SegmentInfo(
            segment_id=seg_id,
            stations=list(entry["stations"]),
            borrowed_station=bool(entry.get("borrowed", False)),
        )
        for seg_id, entry in doc["segments"].items()
    ]


def assigned_stations(segments: list[SegmentInfo]) -> list[str]:
    seen: dict[str, None] = {}
    for seg in segments:
        for icao in seg.stations:
            seen.setdefault(icao, None)
    return list(seen)


def load_station_coords(data_dir: Path) -> dict[str, tuple[float, float]]:
    """icao -> (lat, lon), from the FAA airport waypoints (ident TPA -> KTPA)."""
    doc = json.loads((data_dir / "corridor" / "waypoints.json").read_text())
    return {
        "K" + w["ident"]: (float(w["lat"]), float(w["lon"]))
        for w in doc["waypoints"]
        if isinstance(w.get("ident"), str) and len(w["ident"]) == 3
    }


def load_segment_lines(data_dir: Path) -> dict[str, list[tuple[float, float]]]:
    """segment id -> [(lon, lat), ...] from data/corridor/segments.geojson."""
    doc = json.loads((data_dir / "corridor" / "segments.geojson").read_text())
    return {
        f["properties"]["id"]: [(float(x), float(y)) for x, y in f["geometry"]["coordinates"]]
        for f in doc["features"]
    }


def no_data_status(
    info: SegmentInfo,
    valid_at: datetime,
    message: str,
    *,
    subject: str,
    threshold_source: str,
    missing_all: bool = False,
    missing: list[str] | None = None,
) -> SegmentStatus:
    """Red NO_DATA for a segment we cannot judge (rule 2: unknown means red).

    Traffic is also red here: nothing is known about it either. `NO_PREDICTION` is added because
    the contract requires it whenever `p_below_limits` is None.
    """
    return SegmentStatus(
        segment_id=info.segment_id,
        valid_at=valid_at,
        color="red",
        weather_color="red",
        traffic_color="red",
        hits=[
            RuleHit(
                rule_id="NO_DATA",
                color="red",
                message=message,
                threshold_source=threshold_source,
                fact_ids=[fact_ids.freshness(subject, valid_at)],
            ),
            RuleHit(
                rule_id="NO_PREDICTION",
                color="yellow",
                message="no forecast model yet",
                threshold_source=th.SPEC,
            ),
        ],
        p_below_limits=None,
        stations=list(info.stations),
        missing_stations=list(info.stations) if missing_all else sorted(missing or []),
        borrowed_station=info.borrowed_station,
    )


def traffic_down_hits(feeds: list[FeedStatus], now: datetime) -> tuple[list[RuleHit], str | None]:
    """Traffic hits that come from the FEED itself (the same on every segment).

    - down or older than TRAFFIC_MAX_AGE: red NO_DATA (rule 2);
    - healthy but older than TRAFFIC_GAP_AGE: yellow TRAFFIC_COVERAGE_GAP ("gap in traffic
      coverage", AGENTS.md rule 2: a partial coverage gap is yellow);
    - otherwise none. Hits from aircraft near a segment come from `traffic_hits_for`.

    Returns (hits, error text for the freshness fact).
    """
    fs = next((f for f in feeds if f.feed == "traffic"), None)
    if fs is not None and fs.ok and not fs.stale:
        age = fs.age_s or 0.0
        if age <= th.TRAFFIC_GAP_AGE.value:
            return [], None
        err = f"gap in traffic coverage: newest snapshot {round(age)} s old"
        gap = RuleHit(
            rule_id="TRAFFIC_COVERAGE_GAP",
            color="yellow",
            message=err,
            observed=round(age),
            threshold=th.TRAFFIC_GAP_AGE.value,
            threshold_source=th.TRAFFIC_GAP_AGE.source,
            fact_ids=[fact_ids.freshness("traffic", now)],
        )
        return [gap], err
    if fs is None or not fs.ok:
        msg, err = "traffic feed down", (fs.error if fs else None) or "traffic feed down"
    else:
        age_txt = f"{round((fs.age_s or 0) / 60)} min old"
        msg, err = f"traffic data too old ({age_txt})", f"traffic data {age_txt}"
    hit = RuleHit(
        rule_id="NO_DATA",
        color="red",
        message=msg,
        observed="traffic feed",
        threshold=th.TRAFFIC_MAX_AGE.value,
        threshold_source=th.TRAFFIC_MAX_AGE.source,
        fact_ids=[fact_ids.freshness("traffic", now)],
    )
    return [hit], err


def _evaluate_segments(
    segments: list[SegmentInfo],
    stations: list[StationObs],
    hazards: list[HazardArea],
    failed_feeds: frozenset[str],
    now: datetime,
    data_dir: Path,
    traffic_hits: list[RuleHit] | None = None,
    predict: Callable[[str, datetime], Forecast] | None = None,
    segment_traffic_hits: Callable[[str], list[RuleHit]] | None = None,
    segment_extra_hits: Callable[[str], list[RuleHit]] | None = None,
) -> list[SegmentStatus]:
    """Code-decided colors. Anything that goes wrong is red NO_DATA for that segment."""
    rules: Any = None
    coords: dict[str, tuple[float, float]] = {}
    lines: dict[str, list[tuple[float, float]]] = {}
    setup_error: str | None = None
    try:
        rules = importlib.import_module("skycheck.core.rules")
        coords = load_station_coords(data_dir)
        lines = load_segment_lines(data_dir)
    except Exception as exc:  # missing module or unreadable corridor data
        LOG.exception("cannot set up segment evaluation")
        setup_error = f"{type(exc).__name__}: {exc}"
    obs_by_icao = {s.icao: s for s in stations}
    out: list[SegmentStatus] = []
    for info in segments:
        try:
            if setup_error is not None:
                raise RuntimeError(f"segment evaluation unavailable ({setup_error})")
            absent = [i for i in info.stations if i not in coords]
            if absent:
                raise KeyError(f"no coordinates for stations {absent}")
            fc = (predict or _no_forecast)(info.segment_id, now)
            status: SegmentStatus = rules.evaluate_segment(
                rules.SegmentInputs(
                    segment_id=info.segment_id,
                    valid_at=now,
                    stations=list(info.stations),
                    borrowed_station=info.borrowed_station,
                    obs_by_icao=obs_by_icao,
                    station_coords=coords,
                    line=lines[info.segment_id],
                    hazards=hazards,
                    failed_feeds=failed_feeds,
                    p_below_limits=fc.p_below_limits,  # None -> NO_PREDICTION (at best yellow)
                    prediction_cause=fc.cause,
                    extra_hits=segment_extra_hits(info.segment_id) if segment_extra_hits else [],
                    traffic_hits=[
                        *(traffic_hits or []),
                        *(segment_traffic_hits(info.segment_id) if segment_traffic_hits else []),
                    ],
                )
            )
            if status.segment_id != info.segment_id:
                raise ValueError(f"rules returned {status.segment_id} for {info.segment_id}")
        except Exception as exc:  # never fall through to green
            LOG.exception("segment %s evaluation failed", info.segment_id)
            status = no_data_status(
                info,
                now,
                f"segment evaluation failed: {type(exc).__name__}",
                subject="INTERNAL",
                threshold_source=th.TEAM,
            )
        out.append(status)
    return out


# ------------------------------------------------------------------ flights at their ETAs (M3)
def _no_forecast(segment_id: str, valid_at: datetime) -> Forecast:
    del segment_id, valid_at
    return NO_FORECAST  # (None, None): NO_PREDICTION, at best yellow (rule 2)


HORIZON_OFFSETS_MIN = (60, 120, 180)  # the slider's +1 h / +2 h / +3 h; offset 0 is `statuses`


@dataclass(frozen=True)
class EtaContext:
    """What a flight's segments are judged with: the cycle's data, as of `now`."""

    now: datetime
    obs_by_icao: dict[str, StationObs]
    coords: dict[str, tuple[float, float]]
    lines: dict[str, list[tuple[float, float]]]
    failed_feeds: frozenset[str]
    hazards_at: Callable[[datetime], list[HazardArea]]
    # times in (lo, hi] at which some hazard area starts (to catch areas that begin mid-segment)
    hazard_starts: Callable[[datetime, datetime], list[datetime]]
    traffic_hits: tuple[RuleHit, ...] = ()
    conflicts: tuple[conflict.Conflict, ...] = ()  # applied to each SIM flight's own ETAs
    # the weather model at the ETA: (segment_id, valid_at) -> Forecast. None = no model.
    predict: Callable[[str, datetime], Forecast] | None = None
    # validated PIREP hits still in force at a time: (segment_id, t) -> hits (ADR 0011)
    pirep_hits: Callable[[str, datetime], list[RuleHit]] | None = None


# Rules judged from the observations or the prediction (or freshness) as of the cycle's `now`;
# status_at_eta takes these from the base evaluation. Every other hit that an evaluation at an
# ETA produces (CWA thunderstorm areas today, validated PIREPs in M8, ...) depends on the TIME
# and is merged into the flight's status, de-duplicated. Add a rule id here only if it is
# decided from METAR/prediction/freshness. Pinned by tests/test_flights.py.
OBS_OR_PREDICTION_RULE_IDS = frozenset(
    {
        "NO_DATA",
        "NO_PREDICTION",
        "VIS_LT_3",
        "VIS_3_5",
        "CEIL_LT_1000",
        "CEIL_1000_3000",
        "P_BELOW_GT_30",
        "P_BELOW_GT_60",
    }
)
_PREDICTION_RULE_IDS = frozenset({"NO_PREDICTION", "P_BELOW_GT_30", "P_BELOW_GT_60"})


def _is_time_dependent_hit(hit: RuleHit) -> bool:
    if hit.rule_id in OBS_OR_PREDICTION_RULE_IDS:
        return False
    # an on-station thunderstorm cites METAR facts: it is already in the base evaluation
    return not all(f.startswith("F-METAR-") for f in hit.fact_ids)


def _hit_key(hit: RuleHit) -> tuple[str, tuple[str, ...]]:
    return hit.rule_id, tuple(hit.fact_ids)


def _rekey_prediction(hit: RuleHit, old: str, new: str) -> RuleHit:
    if hit.rule_id not in _PREDICTION_RULE_IDS:
        return hit
    return hit.model_copy(update={"fact_ids": [new if f == old else f for f in hit.fact_ids]})


def is_pipeline_error(hit: RuleHit) -> bool:
    """The NO_DATA hit `core.rules` produces when a segment's pipeline threw."""
    rules = importlib.import_module("skycheck.core.rules")
    return bool(hit.observed == rules.PIPELINE_ERROR)


def status_at_eta(
    info: SegmentInfo, enter_at: datetime, exit_at: datetime, ctx: EtaContext
) -> SegmentStatus:
    """The segment's status as the flight will meet it, entering at `enter_at` and leaving at
    `exit_at` (valid_at = enter_at). The colour is max(observation rules now, hazards, the
    weather model at the ETA) (ADR 0007); every part can only RAISE it (rule 3).

    * Observations persist: the latest METARs are assumed to hold at the ETA.
    * The model's p_below_limits is taken at lead = ETA - now (`ctx.predict`); no model, a lead
      beyond 180 min or any failure is NO_PREDICTION (yellow at best). The prediction hit cites
      `F-PRED-<segment>-<ETA minute>`.
    * Hazards: a CWA's valid_to is the PRODUCT's expiry, not the storm's end, so a flight is
      judged against every area in force NOW and every area that starts at or before the
      segment's exit (ADR 0005). An area that expires before the ETA still counts.
    * Freshness is judged at the cycle's `now`, never at the future ETA.
    `rules` judges freshness and hazard validity with one `valid_at`, so this runs it at `now`
    with NO hazards (station rules, NO_DATA, failed feeds, prediction), then with the hazards in
    force at each moment above, keeping only the time-dependent hits
    (`_is_time_dependent_hit`). Never uses observations from the future.
    """
    rules = importlib.import_module("skycheck.core.rules")
    fc = (ctx.predict or _no_forecast)(info.segment_id, enter_at)

    def inputs(at: datetime, hazards: list[HazardArea], pireps: bool = True) -> Any:
        return rules.SegmentInputs(
            segment_id=info.segment_id,
            valid_at=at,
            stations=list(info.stations),
            borrowed_station=info.borrowed_station,
            obs_by_icao=ctx.obs_by_icao,
            station_coords=ctx.coords,
            line=ctx.lines[info.segment_id],
            hazards=hazards,
            failed_feeds=ctx.failed_feeds,
            p_below_limits=fc.p_below_limits,
            prediction_cause=fc.cause,
            extra_hits=ctx.pirep_hits(info.segment_id, at) if pireps and ctx.pirep_hits else [],
            traffic_hits=ctx.traffic_hits,
        )

    # PIREP hits are time dependent (they age out): they enter only through `checked` below
    base: SegmentStatus = rules.evaluate_segment(inputs(ctx.now, [], pireps=False))
    haz_time = max(enter_at, ctx.now)  # a segment already entered is judged by today's data
    times = [ctx.now, haz_time, *ctx.hazard_starts(ctx.now, max(exit_at, haz_time))]
    checked: list[SegmentStatus] = [
        # PIREPs only from the segment's own time on (they age out of later ETAs)
        rules.evaluate_segment(inputs(t, ctx.hazards_at(t), pireps=t >= haz_time))
        for t in dict.fromkeys(times)
    ]
    if any(is_pipeline_error(h) for st in [base, *checked] for h in st.hits):
        raise RuntimeError(f"segment pipeline error for {info.segment_id}")
    seen = {_hit_key(h) for h in base.hits}
    extra: list[RuleHit] = []
    for at in checked:
        for h in at.hits:
            if _is_time_dependent_hit(h) and _hit_key(h) not in seen:
                seen.add(_hit_key(h))
                extra.append(h)
    old_id = fact_ids.prediction(info.segment_id, ctx.now)
    new_id = fact_ids.prediction(info.segment_id, haz_time)
    base_hits = [_rekey_prediction(h, old_id, new_id) for h in base.hits]
    weather = rules.combine(base.weather_color, *(h.color for h in extra))
    merged = base.model_copy(
        update={
            "valid_at": enter_at,
            "hits": [*base_hits, *extra],
            "weather_color": weather,
            "color": rules.combine(base.color, weather),
        }
    )
    return SegmentStatus.model_validate(merged.model_dump())  # re-check rules 2 and 3


def raise_with_hits(st: SegmentStatus, hits: list[RuleHit]) -> SegmentStatus:
    """Add traffic hits to a status. They can only RAISE its color (safety rule 3)."""
    if not hits:
        return st
    traffic = worst(st.traffic_color, *(h.color for h in hits))
    upd = {
        "hits": [*st.hits, *hits],
        "traffic_color": traffic,
        "color": worst(st.color, traffic),
    }
    return SegmentStatus.model_validate({**st.model_dump(), **upd})


def flight_state(
    planned: PlannedFlight, now: datetime
) -> Literal["scheduled", "airborne", "landed"]:
    """approved/held come from the decision store (M4)."""
    if planned.departure_at > now:
        return "scheduled"
    last_exit = planned.timings[-1].exit_at if planned.timings else planned.departure_at
    return "airborne" if now <= last_exit else "landed"


def _flight_detail(
    planned: PlannedFlight, statuses: list[SegmentStatus], now: datetime
) -> FlightDetail:
    first, last = planned.route_id.split("-", 1)
    origin, destination = (last, first) if planned.reverse else (first, last)
    flight = Flight(
        id=planned.id,
        route_id=planned.route_id,
        origin=origin,
        destination=destination,
        departure_at=planned.departure_at,
        cruise_mph=planned.cruise_mph,
        cruise_alt_ft=planned.cruise_alt_ft,
        timings=list(planned.timings),
        status=worst(*(s.color for s in statuses)) if statuses else "red",
        state=flight_state(planned, now),
    )
    return FlightDetail(flight=flight, statuses_at_eta=statuses)


def no_data_flight(
    planned: PlannedFlight,
    infos: dict[str, SegmentInfo],
    now: datetime,
    message: str,
    *,
    subject: str = "INTERNAL",
    fact_time: datetime | None = None,
    threshold_source: th.ThresholdSource = th.TEAM,
    state: str | None = None,
) -> FlightDetail:
    """Every segment of the flight red NO_DATA (never green). Statuses sit at their ETAs."""
    out: list[SegmentStatus] = []
    for t in planned.timings:
        info = infos.get(t.segment_id) or SegmentInfo(segment_id=t.segment_id, stations=["NONE"])
        st = no_data_status(
            info, fact_time or now, message, subject=subject, threshold_source=threshold_source
        )
        out.append(st.model_copy(update={"valid_at": t.enter_at}))
    detail = _flight_detail(planned, out, now)
    if state is None:
        return detail
    flight = detail.flight.model_copy(update={"state": state})
    return FlightDetail(flight=flight, statuses_at_eta=detail.statuses_at_eta)


def _flight_details(
    planned: list[PlannedFlight],
    segments: list[SegmentInfo],
    ctx: EtaContext,
) -> list[FlightDetail]:
    infos = {s.segment_id: s for s in segments}
    out: list[FlightDetail] = []
    for p in planned:
        try:
            mine = [c for c in ctx.conflicts if c.flight_id == p.id]
            statuses = [
                raise_with_hits(
                    status_at_eta(infos[t.segment_id], t.enter_at, t.exit_at, ctx),
                    conflict.traffic_hits(mine, t.segment_id, ctx.now),
                )
                for t in p.timings
            ]
            out.append(_flight_detail(p, statuses, ctx.now))
        except Exception as exc:  # never green by accident
            LOG.exception("flight %s status failed", p.id)
            out.append(
                no_data_flight(p, infos, ctx.now, f"flight status failed: {type(exc).__name__}")
            )
    return out


def _now_labelled(details: list[FlightDetail], now: datetime) -> list[SegmentStatus]:
    """Flight statuses with valid_at = now: their NO_DATA/prediction facts are keyed to now."""
    return [s.model_copy(update={"valid_at": now}) for d in details for s in d.statuses_at_eta]


def attach_flight_facts(flights: list[FlightDetail], facts: list[Fact]) -> list[FlightDetail]:
    """Fill FlightDetail.facts with the facts its statuses' hits cite (raw links resolve)."""
    by_id = {f.id: f for f in facts}
    out: list[FlightDetail] = []
    for d in flights:
        cited = dict.fromkeys(fid for s in d.statuses_at_eta for h in s.hits for fid in h.fact_ids)
        out.append(d.model_copy(update={"facts": [by_id[i] for i in cited if i in by_id]}))
    return out


def reage_result(result: CycleResult, wall_now: datetime) -> CycleResult:
    """What the public API serves: the stored result with colors re-aged (M1 review).

    If the worker's result is older than FEED_FETCH_MAX_AGE (or the reader's clock is behind the
    writer's beyond tolerance), EVERY segment is red NO_DATA: a dead worker must never freeze
    colors on screen. A segment in `segments` that has no status is red NO_DATA too.
    """
    since = (wall_now - result.written_at).total_seconds()
    limit = th.feed_max_age_s("metar")
    worker_stale = since > limit or since < -th.FUTURE_AGE_TOLERANCE_S
    have = {s.segment_id: s for s in result.statuses}
    infos = {i.segment_id: i for i in result.segments}
    flights_ok = all(t.segment_id in infos for d in result.flights for t in d.flight.timings)
    traffic_aged = _traffic_aged_hit(result, since)
    # A METAR that was fresh when the worker ran may be too old now: its age keeps growing by the
    # wall time since the result was written (ADR 0002). Those stations' segments go red NO_DATA.
    elapsed = max(0.0, since)
    limit_s = th.METAR_MAX_AGE.value * 60
    aged = [
        o.model_copy(update={"age_s": o.age_s + elapsed}) if o.age_s is not None else o
        for o in result.stations
    ]
    stale_st = {o.icao: o.age_s for o in aged if not o.missing and (o.age_s or 0) > limit_s}
    stale_seg = {
        i.segment_id: sorted(x for x in i.stations if x in stale_st)
        for i in result.segments
        if any(x in stale_st for x in i.stations)
    }
    if (
        not worker_stale
        and flights_ok
        and not stale_seg
        and traffic_aged is None
        and all(i.segment_id in have for i in result.segments)
    ):
        return result.model_copy(update={"stations": aged}) if elapsed else result
    statuses: list[SegmentStatus] = []
    facts: dict[str, Fact] = {f.id: f for f in result.facts}

    def add_fact(subject: str, msg: str, values: Mapping[str, float | str]) -> None:
        fid = fact_ids.freshness(subject, result.valid_at)
        facts.setdefault(
            fid,
            Fact(
                id=fid,
                kind="freshness",
                text=msg,
                values=dict(values),
                source="SkyCheck freshness check",
                observed_at=result.valid_at,
                sim=False,
            ),
        )

    def stale_station_msg(icaos: list[str]) -> tuple[str, str, dict[str, float | str]]:
        worst_icao = max(icaos, key=lambda x: stale_st[x] or 0)
        mins = round((stale_st[worst_icao] or 0) / 60)
        msg = (
            f"METAR at {', '.join(icaos)} too old now "
            f"({mins} min at {worst_icao}, limit {th.METAR_MAX_AGE.value:g} min)"
        )
        return msg, worst_icao, {"age_min": mins}

    age_min = round(since / 60)
    stale_msg = f"worker result is {age_min} min old (limit {limit / 60:.0f} min)"
    values: Mapping[str, float | str]
    replaced: dict[str, SegmentStatus] = {}
    for info in result.segments:
        if not worker_stale and info.segment_id in have and info.segment_id not in stale_seg:
            statuses.append(have[info.segment_id])
            continue
        if worker_stale:
            msg, subject, values = stale_msg, "WORKER", {"age_min": age_min}
        elif info.segment_id in stale_seg:
            msg, subject, values = stale_station_msg(stale_seg[info.segment_id])
        else:
            msg, subject, values = "no status was computed for this segment", "INTERNAL", {}
        replaced[info.segment_id] = no_data_status(
            info,
            result.valid_at,
            msg,
            subject=subject,
            threshold_source=th.METAR_MAX_AGE.source
            if info.segment_id in stale_seg and not worker_stale
            else th.FEED_FETCH_MAX_AGE.source,
            missing_all=worker_stale or info.segment_id not in stale_seg,
            missing=stale_seg.get(info.segment_id),
        )
        statuses.append(replaced[info.segment_id])
        add_fact(subject, msg, values)
    flights = result.flights
    if stale_seg and not worker_stale and flights_ok:
        flights = [
            _age_flight(d, infos, stale_seg, stale_station_msg, result, add_fact) for d in flights
        ]
    if worker_stale or not flights_ok:
        # Every flight is red NO_DATA too: a flight card must not outlive its data.
        if worker_stale:
            msg, subject, values = stale_msg, "WORKER", {"age_min": age_min}
        else:
            msg, subject, values = "no segment information for this flight", "INTERNAL", {}
        flights = [
            no_data_flight(
                PlannedFlight(
                    id=d.flight.id,
                    route_id=d.flight.route_id,
                    reverse=d.flight.origin != d.flight.route_id.split("-", 1)[0],
                    departure_at=d.flight.departure_at,
                    cruise_mph=d.flight.cruise_mph,
                    cruise_alt_ft=d.flight.cruise_alt_ft,
                    timings=tuple(d.flight.timings),
                ),
                infos,
                result.valid_at,
                msg,
                subject=subject,
                threshold_source=th.FEED_FETCH_MAX_AGE.source,
                state=d.flight.state,  # approved/held (M4) survive; only the colors go red
            )
            for d in result.flights
        ]
        add_fact(subject, msg, values)
    horizons = _age_horizons(result, infos, replaced)
    if traffic_aged is not None:  # traffic older now: yellow gap or red NO_DATA (rule 2)
        hit, msg, values = traffic_aged
        statuses = [_with_traffic_red(x, hit) for x in statuses]
        horizons = [
            h.model_copy(update={"statuses": [_with_traffic_red(x, hit) for x in h.statuses]})
            for h in horizons
        ]
        flights = [_traffic_red_flight(d, hit) for d in flights]
        add_fact("TRAFFIC-AGED", msg, values)  # own id: never reuses the cycle's gap fact text
    return result.model_copy(
        update={
            "statuses": statuses,
            "horizons": horizons,
            "facts": list(facts.values()),
            "flights": attach_flight_facts(flights, list(facts.values())),
            "stations": aged,
        }
    )


def select_horizon(result: CycleResult, at: str | None) -> CycleResult:
    """The result with `statuses` replaced by the slider horizon `at` selects.

    `at` is an offset in minutes (0..180) or an ISO time within 3 h after the result's
    valid_at; it picks the nearest of Now/+60/+120/+180 (a tie goes to the later, more
    cautious one). Raises ValueError for anything else (the API answers 422), and LookupError
    if the result has no such horizon (503: never serve "now" colors for a later time).
    """
    if at is None or not at.strip():
        return result
    text = at.strip()
    try:
        if text.lstrip("+").isdigit():
            offset = float(int(text))
        else:
            t = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if t.tzinfo is None:
                raise ValueError("an ISO time needs a time zone")
            offset = (t - result.valid_at).total_seconds() / 60.0
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"`at` must be minutes 0..180 or an ISO UTC time: {exc}") from exc
    if not 0 <= offset <= 180:
        raise ValueError("`at` must be 0..180 minutes after the cycle's valid_at")
    chosen = min((0, *HORIZON_OFFSETS_MIN), key=lambda o: (abs(o - offset), -o))
    if chosen == 0:
        return result
    horizon = next((h for h in result.horizons if h.offset_min == chosen), None)
    if horizon is None:
        raise LookupError(f"no +{chosen} min horizon in the latest cycle")
    return result.model_copy(update={"statuses": horizon.statuses})


def _age_horizons(
    result: CycleResult, infos: dict[str, SegmentInfo], replaced: dict[str, SegmentStatus]
) -> list[HorizonStatuses]:
    """Horizons follow the same re-aging as `statuses`: a segment that went red NO_DATA now is
    red NO_DATA at every horizon; a segment a horizon lacks is red too."""
    out: list[HorizonStatuses] = []
    for h in result.horizons:
        have = {x.segment_id: x for x in h.statuses}
        sts: list[SegmentStatus] = []
        for seg_id, info in infos.items():
            if seg_id in replaced:
                sts.append(replaced[seg_id].model_copy(update={"valid_at": h.valid_at}))
            elif seg_id in have:
                sts.append(have[seg_id])
            else:
                sts.append(
                    no_data_status(
                        info,
                        h.valid_at,
                        "no status was computed for this segment",
                        subject="INTERNAL",
                        threshold_source=th.FEED_FETCH_MAX_AGE.source,
                        missing_all=True,
                    )
                )
        out.append(h.model_copy(update={"statuses": sts}))
    return out


def _traffic_aged_hit(
    result: CycleResult, since_written: float
) -> tuple[RuleHit, str, dict[str, float | str]] | None:
    """Red NO_DATA hit when the traffic data has grown older than TRAFFIC_MAX_AGE since the
    cycle: age = (traffic age at the cycle) + (wall time since the result was written)."""
    fs = next((f for f in result.feeds if f.feed == "traffic"), None)
    if fs is None or not fs.ok or fs.last_success_at is None:
        return None  # the cycle itself already made traffic red (traffic_down_hits)
    age_at_cycle = (result.valid_at - fs.last_success_at).total_seconds()
    age = age_at_cycle + max(0.0, since_written)
    if age <= th.TRAFFIC_GAP_AGE.value:
        return None
    if age <= th.feed_max_age_s("traffic"):  # partial gap now: yellow (rule 2), like the cycle
        if age_at_cycle > th.TRAFFIC_GAP_AGE.value:
            return None  # the cycle already added the gap hit
        msg = f"gap in traffic coverage: newest snapshot {round(age)} s old"
        gap = RuleHit(
            rule_id="TRAFFIC_COVERAGE_GAP",
            color="yellow",
            message=msg,
            observed=round(age),
            threshold=th.TRAFFIC_GAP_AGE.value,
            threshold_source=th.TRAFFIC_GAP_AGE.source,
            fact_ids=[fact_ids.freshness("traffic-aged", result.valid_at)],
        )
        return gap, msg, {"age_s": round(age)}
    mins = round(age / 60)
    msg = f"traffic data too old ({mins} min old)"
    hit = RuleHit(
        rule_id="NO_DATA",
        color="red",
        message=f"traffic data too old ({mins} min old)",
        observed="traffic feed",
        threshold=th.TRAFFIC_MAX_AGE.value,
        threshold_source=th.TRAFFIC_MAX_AGE.source,
        fact_ids=[fact_ids.freshness("traffic-aged", result.valid_at)],
    )
    return hit, msg, {"age_min": mins}


def _with_traffic_red(st: SegmentStatus, hit: RuleHit) -> SegmentStatus:
    """Add a re-aged traffic hit (red NO_DATA or yellow gap). It can only raise (rule 3)."""
    if any(h.rule_id == hit.rule_id and h.fact_ids == hit.fact_ids for h in st.hits):
        return st
    upd = {
        "hits": [*st.hits, hit],
        "traffic_color": worst(st.traffic_color, hit.color),
        "color": worst(st.color, hit.color),
    }
    return SegmentStatus.model_validate(st.model_copy(update=upd).model_dump())


def _traffic_red_flight(d: FlightDetail, hit: RuleHit) -> FlightDetail:
    out = [_with_traffic_red(x, hit) for x in d.statuses_at_eta]
    flight = d.flight.model_copy(
        update={"status": worst(*(x.color for x in out)) if out else "red"}
    )
    return FlightDetail(flight=flight, statuses_at_eta=out, facts=d.facts)


def _age_flight(
    d: FlightDetail,
    infos: dict[str, SegmentInfo],
    stale_seg: dict[str, list[str]],
    describe: Callable[[list[str]], tuple[str, str, dict[str, float | str]]],
    result: CycleResult,
    add_fact: Callable[[str, str, Mapping[str, float | str]], None],
) -> FlightDetail:
    """Red NO_DATA at the flight's segments whose stations' METARs have aged out since the cycle."""
    out: list[SegmentStatus] = []
    for t, st in zip(d.flight.timings, d.statuses_at_eta, strict=True):
        icaos = stale_seg.get(t.segment_id)
        if not icaos:
            out.append(st)
            continue
        msg, subject, values = describe(icaos)
        new = no_data_status(
            infos[t.segment_id],
            result.valid_at,
            msg,
            subject=subject,
            threshold_source=th.METAR_MAX_AGE.source,
            missing=icaos,
        )
        add_fact(subject, msg, values)
        out.append(new.model_copy(update={"valid_at": t.enter_at}))
    flight = d.flight.model_copy(update={"status": worst(*(x.color for x in out))})
    return FlightDetail(flight=flight, statuses_at_eta=out)


def _fetch(source: Source, feed: FeedName, now: datetime) -> FeedResult:
    try:
        return source.fetch(feed, now)
    except Exception as exc:  # a crash must never look like "fine" (rule 2)
        LOG.exception("feed %s raised", feed)
        return FeedResult(
            feed=feed,
            ok=False,
            fetched_at=now,
            error=f"{feed}: unexpected {type(exc).__name__}: {exc}",
        )


def _feed_status(
    feed: FeedName, result: FeedResult, previous: CycleResult | None, now: datetime
) -> FeedStatus:
    last_success = result.fetched_at if result.ok else None
    if last_success is None and previous is not None:
        prev = next((f for f in previous.feeds if f.feed == feed), None)
        last_success = prev.last_success_at if prev else None
    age = (now - last_success).total_seconds() if last_success else None
    return status_from_age(
        feed, ok=result.ok, last_success_at=last_success, error=result.error, age_s=age
    )


def status_from_age(
    feed: FeedName,
    *,
    ok: bool,
    last_success_at: datetime | None,
    error: str | None,
    age_s: float | None,
) -> FeedStatus:
    """stale = not ok, or age over the feed's limit, or a timestamp from the future."""
    if age_s is not None and age_s < 0 and age_s >= -th.FUTURE_AGE_TOLERANCE_S:
        age_s = 0.0
    stale = (
        (not ok)
        or age_s is None
        or age_s < 0  # beyond the tolerance: a timestamp from the future is not fresh
        or age_s > th.feed_max_age_s(feed)
    )
    return FeedStatus(
        feed=feed,
        ok=ok,
        last_success_at=last_success_at,
        age_s=age_s,
        stale=stale,
        error=None if ok else (error or "feed failed"),
    )


def feed_status(
    feed: FeedName,
    *,
    ok: bool,
    last_success_at: datetime | None,
    error: str | None,
    now: datetime,
) -> FeedStatus:
    age = (now - last_success_at).total_seconds() if last_success_at else None
    return status_from_age(feed, ok=ok, last_success_at=last_success_at, error=error, age_s=age)


def reage(result: CycleResult, wall_now: datetime) -> list[FeedStatus]:
    """Feed statuses aged for a reader: (valid_at - t) + (wall_now - written_at).

    In live mode valid_at == written_at so this is plain `wall_now - t`. In replay the first
    term is replay-time age at the cycle and the second is real time elapsed since.
    """
    since_written = (wall_now - result.written_at).total_seconds()
    # Reader clock behind the writer: a tiny gap is jitter (0); a larger one must not hide
    # age, so it makes every feed stale (negative age beyond tolerance -> stale).
    clock_skewed = since_written < -th.FUTURE_AGE_TOLERANCE_S
    since_written = max(0.0, since_written)
    out: list[FeedStatus] = []
    for f in result.feeds:
        age = None
        if f.last_success_at is not None:
            age = (result.valid_at - f.last_success_at).total_seconds() + since_written
            if clock_skewed:
                age = -(th.FUTURE_AGE_TOLERANCE_S + 1)
        out.append(
            status_from_age(
                f.feed, ok=f.ok, last_success_at=f.last_success_at, error=f.error, age_s=age
            )
        )
    return out


def _station_obs(icao: str, metar: FeedResult, now: datetime) -> StationObs:
    if not metar.ok or icao in metar.missing_stations:
        return missing_obs(icao)
    obs = latest_obs(icao, metar.records, at=now)  # a report from the future is ignored
    if obs.observed_at is None:
        return obs
    return obs.model_copy(update={"age_s": (now - obs.observed_at).total_seconds()})


def _with_coords(stations: list[StationObs], data_dir: Path) -> list[StationObs]:
    """Station positions for the map markers. Unreadable corridor data leaves them None."""
    try:
        coords = load_station_coords(data_dir)
    except Exception:
        LOG.exception("station coordinates unavailable")
        return stations
    return [
        s.model_copy(update={"lat": coords[s.icao][0], "lon": coords[s.icao][1]})
        if s.icao in coords
        else s
        for s in stations
    ]


@dataclass(frozen=True)
class TrafficLayer:
    tracks: list[TrafficTrack]  # observed aircraft (sim=False) then SIM taxis (sim=True)
    label: str | None
    planned: list[PlannedFlight]
    conflicts: list[conflict.Conflict]
    conflict_error: str | None = None  # set when the conflict check itself failed


def load_entry_exit(data_dir: Path) -> dict[str, tuple[float, float]]:
    """ident -> (lat, lon) of each corridor entry/exit point (data/corridor/entry_exit.geojson)."""
    doc = json.loads((data_dir / "corridor" / "entry_exit.geojson").read_text())
    return {
        f["properties"]["ident"]: (
            float(f["geometry"]["coordinates"][1]),
            float(f["geometry"]["coordinates"][0]),
        )
        for f in doc["features"]
    }


def _provisional_flight(p: PlannedFlight, now: datetime) -> Flight:
    """The flight as the conflict check needs it (timings, state); its color is filled in later."""
    first, last = p.route_id.split("-", 1)
    origin, destination = (last, first) if p.reverse else (first, last)
    return Flight(
        id=p.id,
        route_id=p.route_id,
        origin=origin,
        destination=destination,
        departure_at=p.departure_at,
        cruise_mph=p.cruise_mph,
        cruise_alt_ft=p.cruise_alt_ft,
        timings=list(p.timings),
        status="red",
        state=flight_state(p, now),
    )


def _sim_taxi_tracks(
    flights: list[Flight], lines: dict[str, list[tuple[float, float]]], now: datetime
) -> list[TrafficTrack]:
    """One sim=True track per SIM flight airborne now, at its scheduled position (the same
    `conflict.sim_position` the conflict check uses, so the map and the alerts agree)."""
    out: list[TrafficTrack] = []
    for f in sorted(flights, key=lambda x: x.id):
        pos = conflict.sim_position(f, lines, now) if f.state == "airborne" else None
        if pos is None:
            continue
        out.append(
            TrafficTrack(
                icao24=f.id,
                callsign=f.id,
                sim=True,
                positions=[TrackPoint(lat=pos[0], lon=pos[1], alt_ft=pos[2], t=now)],
                predicted=[],
                source="SkyCheck SIM schedule",
                observed_at=now,
            )
        )
    return out


def _conflict_failed_hit(error: str, now: datetime) -> RuleHit:
    return RuleHit(
        rule_id="NO_DATA",
        color="red",
        message=error,
        observed="traffic conflict check",
        threshold_source=th.TEAM,
        fact_ids=[fact_ids.freshness("traffic", now)],
    )


def _traffic_layer(
    source: Source,
    result: FeedResult,
    previous: CycleResult | None,
    now: datetime,
    source_kind: Literal["live", "replay"],
    data_dir: Path,
) -> TrafficLayer:
    """Tracks, label, SIM taxis and predicted conflicts. Observed tracks only when the traffic
    feed is ok (a failed feed is red NO_DATA elsewhere, never an empty layer that looks like "no
    traffic"). If the layer cannot be built the drawing is lost, not the cycle. If the CONFLICT
    CHECK itself fails, `conflict_error` is set and the cycle makes traffic red NO_DATA on every
    segment (unknown means red)."""
    tracks: list[TrafficTrack] = []
    label: str | None = None
    planned: list[PlannedFlight] = []
    conflicts: list[conflict.Conflict] = []
    error: str | None = None
    lines: dict[str, list[tuple[float, float]]] = {}
    predictor: Predictor | None = None
    try:
        lines = load_segment_lines(data_dir)
    except Exception as exc:
        LOG.exception("segment lines unavailable for the traffic layer")
        error = f"segment lines unavailable: {type(exc).__name__}"
    if result.ok:
        try:
            predictor = trajectory_predictor(get_settings().trajectory_model_path)
            hist_fn = getattr(source, "traffic_history", None)
            hist: TrafficHistory = (
                hist_fn(now, th.TRAFFIC_HISTORY_S.value)
                if hist_fn
                else TrafficHistory(snapshots=[])
            )
            # live is stateless: earlier positions come from the previous result. Replay does
            # not use it, so the same replay time always gives the same tracks.
            earlier = previous.traffic if previous is not None and source_kind == "live" else []
            tracks = build_tracks(
                [*hist.snapshots, result],
                now,
                origin_url=hist.origin_url,
                previous=earlier,
                predictor=predictor,
                lines=lines,
            )
            label = traffic_label(source_kind, hist.origin_url, result.fetched_at)
        except Exception as exc:  # unknown traffic is red, never "no aircraft" (rule 2)
            LOG.exception("traffic tracks failed")
            error = f"traffic tracks failed: {type(exc).__name__}"
    try:
        corridor = load_corridor(data_dir)
        planned = build_schedule(sim_day(now).isoformat(), corridor)
        flights = [_provisional_flight(p, now) for p in planned]
        tracks = [*tracks, *_sim_taxi_tracks(flights, lines, now)]
        if result.ok:
            conflicts = conflict.check_conflicts(
                tracks, flights, lines, load_entry_exit(data_dir), now, learned=predictor
            )
    except Exception as exc:
        LOG.exception("SIM taxis / conflict check failed")
        error = f"traffic conflict check failed: {type(exc).__name__}"
    return TrafficLayer(tracks, label, planned, conflicts, error)


def _forecaster(
    results: dict[FeedName, FeedResult], now: datetime, segments: list[SegmentInfo]
) -> Forecaster:
    """The cycle's weather model view. Any setup failure = no model = NO_PREDICTION."""
    try:
        model = load_weather_model(get_settings().weather_model_path)
        return Forecaster(model, history_from_metars(results["metar"]), now, segments)
    except Exception:
        LOG.exception("forecaster setup failed; every segment is NO_PREDICTION")
        return Forecaster(None, [], now, segments)


def _horizon_statuses(
    segments: list[SegmentInfo], ctx: EtaContext | None, now: datetime
) -> list[HorizonStatuses]:
    """Every segment's status at now + 60/120/180 min: observations persist, the model gives
    p at that lead, CWAs in force now or starting by then count. Failure = red NO_DATA."""
    out: list[HorizonStatuses] = []
    for offset in HORIZON_OFFSETS_MIN:
        t = now + timedelta(minutes=offset)
        sts: list[SegmentStatus] = []
        for info in segments:
            try:
                if ctx is None:
                    raise RuntimeError("no ETA context (corridor data unavailable)")
                sts.append(status_at_eta(info, t, t, ctx))
            except Exception as exc:  # never green by accident
                LOG.exception("horizon +%d min status of %s failed", offset, info.segment_id)
                sts.append(
                    no_data_status(
                        info,
                        t,
                        f"horizon status failed: {type(exc).__name__}",
                        subject="INTERNAL",
                        threshold_source=th.TEAM,
                    )
                )
        out.append(HorizonStatuses(offset_min=offset, valid_at=t, statuses=sts))
    return out


def _relabel(statuses: list[SegmentStatus], now: datetime) -> list[SegmentStatus]:
    return [s.model_copy(update={"valid_at": now}) for s in statuses]


def run_cycle(
    source: Source,
    clock: Clock,
    segments: list[SegmentInfo] | None = None,
    previous: CycleResult | None = None,
    *,
    source_kind: Literal["live", "replay"] = "replay",
    replay_date: str | None = None,
    data_dir: Path | None = None,
    wall_clock: Clock | None = None,
    pirep_reader: Reader | None = None,
    demo_injection: bool | None = None,
) -> CycleResult:
    now = clock.now()
    written_at = (wall_clock or clock).now()
    if segments is None:
        segments = load_segments(data_dir or get_settings().data_dir)
    corridor_dir = data_dir or get_settings().data_dir
    results = {feed: _fetch(source, feed, now) for feed in FEEDS}
    hazards, results = _hazards(results, now)
    pireps, results = _pirep_layer(results, now, corridor_dir, pirep_reader, demo_injection)
    feeds = [_feed_status(feed, results[feed], previous, now) for feed in FEEDS]
    stations = [_station_obs(icao, results["metar"], now) for icao in assigned_stations(segments)]
    failed: dict[str, str] = {
        f: (results[f].error or "feed failed") for f in WEATHER_FEEDS if not results[f].ok
    }
    stations = _with_coords(stations, corridor_dir)
    traffic_hits, traffic_err = traffic_down_hits(feeds, now)
    layer = _traffic_layer(source, results["traffic"], previous, now, source_kind, corridor_dir)
    if layer.conflict_error:  # cannot judge traffic: red NO_DATA on every segment (rule 2)
        traffic_hits = [*traffic_hits, _conflict_failed_hit(layer.conflict_error, now)]
        traffic_err = traffic_err or layer.conflict_error
    forecaster = _forecaster(results, now, segments)
    statuses = _evaluate_segments(
        segments,
        stations,
        hazards,
        frozenset(failed),
        now,
        corridor_dir,
        traffic_hits,
        predict=forecaster,
        segment_traffic_hits=lambda sid: conflict.traffic_hits(layer.conflicts, sid, now),
        segment_extra_hits=lambda sid: pireps.hits_at(sid, now),
    )
    fact_failed = {**failed, **({"traffic": traffic_err} if traffic_err else {})}
    records: dict[str, RawRecord] = {
        r.ref: r for feed in ("metar", "cwa", "gairmet", "pirep") for r in results[feed].records
    }
    ctx, cited = _eta_context(
        stations,
        results,
        failed,
        now,
        corridor_dir,
        traffic_hits,
        forecaster,
        tuple(layer.conflicts),
        pireps,
    )
    planned, flights = _plan_flights(segments, ctx, now, corridor_dir)
    horizons = _horizon_statuses(segments, ctx, now)
    eta_hazards = list(cited.values())
    all_hazards = [*hazards, *(h for h in eta_hazards if h.id not in {x.id for x in hazards})]
    model_facts = forecaster.facts

    def facts_for(
        sts: list[SegmentStatus], fls: list[FlightDetail], hz: list[HorizonStatuses]
    ) -> Any:
        horizon_sts = _relabel([s for h in hz for s in h.statuses], now)
        built, raw_out = build_facts(
            now,
            stations,
            all_hazards,
            [*sts, *horizon_sts, *_now_labelled(fls, now)],
            fact_failed,
            records,
        )
        # the model's own fact (probability, lead, cause) replaces the generic stand-in
        out = [model_facts.get(f.id, f) if f.kind == "prediction" else f for f in built]
        out.extend(pireps.facts)  # validated PIREP fields only (never the raw text)
        # a predicted conflict involves a SIM taxi, so its fact is labeled sim (rule 8)
        have = {f.id for f in out}
        for c in layer.conflicts:
            cf = conflict.conflict_fact(c, now).model_copy(update={"sim": True})
            if cf.id not in have:
                have.add(cf.id)
                out.append(cf)
        # every assessed PIREP's original record is evidence too (flagged ones included)
        have_raw = {r.ref for r in raw_out}
        for v in pireps.views:
            rec = records.get(v.raw_ref) if v.raw_ref else None
            if rec is not None and rec.ref not in have_raw:
                have_raw.add(rec.ref)
                raw_out.append(
                    RawRecordOut(
                        ref=rec.ref,
                        feed=rec.feed,
                        observed_at=rec.observed_at,
                        payload=rec.payload,
                        sim=v.id == STAGED_ID,
                    )
                )
        raw_out.sort(key=lambda r: r.ref)
        return sorted(out, key=lambda f: f.id), raw_out

    facts, raw = facts_for(statuses, flights, horizons)
    known = {f.id for f in facts}
    bad = dangling_fact_ids(statuses, facts)
    infos = {i.segment_id: i for i in segments}
    bad_flights = {
        d.flight.id
        for d in flights
        if {fid for s in d.statuses_at_eta for h in s.hits for fid in h.fact_ids} - known
    }
    bad_horizons = {
        (h.offset_min, s.segment_id)
        for h in horizons
        for s in h.statuses
        if {fid for x in s.hits for fid in x.fact_ids} - known
    }
    if bad or bad_flights or bad_horizons:
        # a hit cites a fact that does not exist: the evidence is broken, so go red
        LOG.error(
            "dangling fact ids, forced to NO_DATA: segments %s flights %s horizons %s",
            bad,
            bad_flights,
            bad_horizons,
        )
        statuses = [
            no_data_status(
                infos[s.segment_id],
                now,
                "rule evidence incomplete (a cited fact is missing)",
                subject="INTERNAL",
                threshold_source=th.TEAM,
            )
            if s.segment_id in bad
            else s
            for s in statuses
        ]
        by_id = {p.id: p for p in planned}
        flights = [
            no_data_flight(
                by_id[d.flight.id],
                infos,
                now,
                "rule evidence incomplete (a cited fact is missing)",
            )
            if d.flight.id in bad_flights
            else d
            for d in flights
        ]
        horizons = [
            h.model_copy(
                update={
                    "statuses": [
                        no_data_status(
                            infos[s.segment_id],
                            h.valid_at,
                            "rule evidence incomplete (a cited fact is missing)",
                            subject="INTERNAL",
                            threshold_source=th.TEAM,
                        )
                        if (h.offset_min, s.segment_id) in bad_horizons
                        else s
                        for s in h.statuses
                    ]
                }
            )
            for h in horizons
        ]
        facts, raw = facts_for(statuses, flights, horizons)
    return CycleResult(
        cycle_id=f"{now:%Y%m%dT%H%M%S}Z",
        generated_at=now,
        valid_at=now,
        written_at=written_at,
        source=source_kind,
        replay_date=replay_date,
        feeds=feeds,
        stations=stations,
        segments=segments,
        statuses=statuses,
        facts=facts,
        hazards=hazards,
        raw=raw,
        flights=attach_flight_facts(flights, facts),
        horizons=horizons,
        traffic=layer.tracks,
        traffic_label=layer.label,
        pireps=pireps.views,
    )


def unavailable_reader(text: str) -> Any:
    """Passed when the PIREP reader cannot be set up: the cycle then fails the pirep feed."""
    raise RuntimeError("PIREP reader unavailable")


def _pirep_layer(
    results: dict[FeedName, FeedResult],
    now: datetime,
    data_dir: Path,
    reader: Reader | None,
    demo_injection: bool | None,
) -> tuple[PirepLayer, dict[FeedName, FeedResult]]:
    """Assess the cycle's PIREPs. If the feed failed there is nothing to assess (NO_DATA is
    already decided by the failed feed). If the ASSESSMENT fails, the feed counts as failed:
    red NO_DATA everywhere (rule 2), never "no PIREPs" (a lower color)."""
    res = results["pirep"]
    if not res.ok:
        return PirepLayer(), results
    settings = get_settings()
    stage = settings.skycheck_demo_injection if demo_injection is None else demo_injection
    records = list(res.records)
    layer: PirepLayer
    try:
        if stage:
            records.append(staged_record(data_dir, now))
        if reader is unavailable_reader:
            raise RuntimeError("PIREP reader unavailable")
        if reader is None:
            from skycheck.llm.gemini import get_provider
            from skycheck.llm.pireps import make_reader

            reader = make_reader(get_provider(settings))
        layer = assess_pirep_layer(records, load_segment_lines(data_dir), now, reader, data_dir)
    except Exception as exc:  # noqa: BLE001 - setup failure is an assessment failure
        LOG.exception("PIREP setup failed")
        layer = PirepLayer(error=f"pirep: assessment failed ({type(exc).__name__})")
    results = dict(results)
    if layer.error is not None:
        results["pirep"] = FeedResult(
            feed="pirep", ok=False, fetched_at=res.fetched_at, error=layer.error
        )
        return PirepLayer(), results
    results["pirep"] = FeedResult(feed="pirep", ok=True, fetched_at=res.fetched_at, records=records)
    LOG.info("cycle.pireps views=%d facts=%d", len(layer.views), len(layer.facts))
    return layer, results


def _eta_context(
    stations: list[StationObs],
    results: dict[FeedName, FeedResult],
    failed: dict[str, str],
    now: datetime,
    data_dir: Path,
    traffic_hits: list[RuleHit],
    forecaster: Forecaster,
    conflicts: tuple[conflict.Conflict, ...] = (),
    pireps: PirepLayer | None = None,
) -> tuple[EtaContext | None, dict[str, HazardArea]]:
    """What flights and horizons are judged with, plus (filled as they are asked) every hazard
    area they cite. None when the corridor data cannot be read (then everything is red)."""
    cited: dict[str, HazardArea] = {}
    try:
        ctx_coords = load_station_coords(data_dir)
        ctx_lines = load_segment_lines(data_dir)
    except Exception:
        LOG.exception("corridor data unavailable for ETA statuses")
        return None, cited
    hazard_records = [
        r for feed in ("cwa", "gairmet") if results[feed].ok for r in results[feed].records
    ]
    # Every area near the corridor whatever its time; each ETA then asks "in force at t?".
    areas = parse_hazards(hazard_records, now, any_time=True).areas

    def hazards_at(t: datetime) -> list[HazardArea]:
        now_in = [h for h in areas if in_force(h, t)]
        cited.update({h.id: h for h in now_in})
        return now_in

    def hazard_starts(lo: datetime, hi: datetime) -> list[datetime]:
        return sorted({h.valid_from for h in areas if h.valid_from and lo < h.valid_from <= hi})

    ctx = EtaContext(
        now=now,
        obs_by_icao={s.icao: s for s in stations},
        coords=ctx_coords,
        lines=ctx_lines,
        failed_feeds=frozenset(failed),
        hazards_at=hazards_at,
        hazard_starts=hazard_starts,
        traffic_hits=tuple(traffic_hits),
        conflicts=conflicts,
        predict=forecaster,
        pirep_hits=pireps.hits_at if pireps is not None else None,
    )
    return ctx, cited


def schedule_error(valid_at: datetime, data_dir: Path) -> str | None:
    """Why the SIM schedule cannot be built (None = it can). The API answers 503 with this
    when a result has no flights, instead of an empty list that looks like "no flights"."""
    try:
        if not build_schedule(sim_day(valid_at).isoformat(), load_corridor(data_dir)):
            return "the SIM schedule is empty"
    except Exception as exc:
        return f"SIM schedule unavailable ({type(exc).__name__})"
    return None


def _plan_flights(
    segments: list[SegmentInfo],
    ctx: EtaContext | None,
    now: datetime,
    data_dir: Path,
) -> tuple[list[PlannedFlight], list[FlightDetail]]:
    """The SIM day's flights with statuses at their ETAs. If the schedule or the ETA context is
    unavailable there are no flights (logged; /api/flights then answers 503, never an empty
    list that looks like "no flights")."""
    try:
        planned = build_schedule(sim_day(now).isoformat(), load_corridor(data_dir))
    except Exception:
        LOG.exception("SIM schedule unavailable")
        return [], []
    if ctx is None:
        LOG.error("SIM flights not colored: corridor data unavailable")
        return [], []
    return planned, _flight_details(planned, segments, ctx)


def _hazards(
    results: dict[FeedName, FeedResult], now: datetime
) -> tuple[list[HazardArea], dict[FeedName, FeedResult]]:
    """Hazard areas in force now. A polygon we cannot read fails its FEED (never dropped)."""
    results = dict(results)
    areas: list[HazardArea] = []
    for feed in ("cwa", "gairmet"):
        res = results[feed]
        if not res.ok:
            continue
        parsed = parse_hazards(res.records, now)
        if parsed.problems:
            LOG.error("%s: unreadable hazard records: %s", feed, parsed.problems)
            results[feed] = FeedResult(
                feed=feed,
                ok=False,
                fetched_at=res.fetched_at,
                error=f"{feed}: {len(parsed.problems)} unreadable hazard record(s)",
            )
        else:
            areas.extend(parsed.areas)
    return areas, results


def summarize(result: CycleResult) -> CycleSummary:
    return CycleSummary(
        cycle_id=result.cycle_id,
        generated_at=result.generated_at,
        valid_at=result.valid_at,
        source=result.source,
        feeds_ok=[f.feed for f in result.feeds if f.ok],
        feeds_failed=[f.feed for f in result.feeds if not f.ok],
        stations_missing=[s.icao for s in result.stations if s.missing],
    )


def run_and_store(settings: Settings | None = None) -> CycleResult:
    """One full worker cycle with the configured source/store/clock (CLI and scheduler)."""
    from skycheck.api.runtime import WorkerRuntime

    return WorkerRuntime.from_settings(settings or get_settings()).run_once()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run SkyCheck cycles locally")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if not args.once:
        parser.error("only --once is supported (use SKYCHECK_LOCAL_SCHEDULER=1 for a loop)")
    summary = summarize(run_and_store())
    print(summary.model_dump_json(indent=2))  # noqa: T201


if __name__ == "__main__":
    main()
