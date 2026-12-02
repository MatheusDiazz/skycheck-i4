"""The 5-minute cycle (AGENTS.md §10): collect, freshness, latest obs, segment colors.

`run_cycle` reads every feed through the Source, builds a `FeedStatus` per feed and a
`StationObs` for EVERY assigned station, and describes the segments. A failure is always
explicit: a feed that raises or fails is `ok=False` and every station it feeds is
`missing` (safety rule 2).

Colors are decided only by `core/` (safety rule 1): `core/freshness.py` gives the red
NO_DATA hits and `core/rules.py` composes them with the weather rules. A segment whose
pipeline raises is red NO_DATA; nothing falls through to green (ADR 0005).
Thunderstorm-within-20 is measured by `core/hazards.py` from CWA areas and METAR TS
stations against the committed segment lines (ADR 0007).

    uv run python -m skycheck.cycle --once     # one local cycle, written to the CycleStore
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

from skycheck.clock import Clock
from skycheck.config import Settings, get_settings
from skycheck.contracts import (
    CycleResult,
    CycleSummary,
    FeedName,
    FeedStatus,
    Flight,
    RawEvidence,
    SegmentInfo,
    SegmentStatus,
    StationObs,
)
from skycheck.core import thresholds as th
from skycheck.core.freshness import missing_status, segment_freshness, traffic_hits
from skycheck.core.geo import Coordinate
from skycheck.core.hazards import problem_hits, thunderstorm_distance
from skycheck.core.rules import combine, evaluate_segment
from skycheck.ingest.obs import latest_obs, missing_obs
from skycheck.ingest.source import FeedResult, Source
from skycheck.ingest.sources import LiveSource
from skycheck.sim.schedule import build_flights, load_routes

LOG = logging.getLogger(__name__)

FEEDS: tuple[FeedName, ...] = get_args(FeedName)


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


@dataclass(frozen=True)
class CorridorGeometry:
    """Committed segment lines and station points (GeoJSON lon, lat) for hazard distances.

    A segment or station absent here is never "far away": the hazard check reports it as
    unknown, which is red NO_DATA (rule 2)."""

    lines: dict[str, list[Coordinate]] = field(default_factory=dict)
    station_locations: dict[str, Coordinate] = field(default_factory=dict)


def load_geometry(data_dir: Path) -> CorridorGeometry:
    """Segment lines from segments.geojson; station points from waypoints.json, where a
    station is the waypoint whose ident is the ICAO id without its leading K."""
    corridor = data_dir / "corridor"
    lines: dict[str, list[Coordinate]] = {}
    for feature in json.loads((corridor / "segments.geojson").read_text())["features"]:
        geometry = feature.get("geometry") or {}
        if geometry.get("type") == "LineString":
            coords = [(float(x), float(y)) for x, y in geometry["coordinates"]]
            lines[str(feature["properties"]["id"])] = coords
    locations: dict[str, Coordinate] = {}
    for wp in json.loads((corridor / "waypoints.json").read_text())["waypoints"]:
        icao = f"K{wp['ident']}"
        if icao in wp.get("stations", []):
            locations[icao] = (float(wp["lon"]), float(wp["lat"]))
    return CorridorGeometry(lines=lines, station_locations=locations)


def cwa_features(result: FeedResult) -> list[tuple[str, object]] | None:
    """(raw_ref, parsed feature) per CWA record; None when the feed failed (unknown).

    A record that is not valid JSON is passed on as its text so the hazard check reports
    it as unmeasurable (NO_DATA) instead of silently dropping it."""
    if not result.ok:
        return None
    out: list[tuple[str, object]] = []
    for rec in result.records:
        try:
            out.append((rec.ref, json.loads(rec.payload)))
        except ValueError:
            out.append((rec.ref, rec.payload))
    return out


def raw_evidence(stations: list[StationObs], cwa: FeedResult) -> list[RawEvidence]:
    """The original records a dispatcher may open from Segment detail: each station's
    METAR used this cycle and every CWA area (as received)."""
    out: dict[str, RawEvidence] = {}
    for obs in stations:
        if obs.raw_ref and obs.raw_text is not None and obs.observed_at is not None:
            out.setdefault(
                obs.raw_ref,
                RawEvidence(
                    ref=obs.raw_ref, feed="metar", observed_at=obs.observed_at, text=obs.raw_text
                ),
            )
    if cwa.ok:
        for rec in cwa.records:
            out.setdefault(
                rec.ref,
                RawEvidence(ref=rec.ref, feed="cwa", observed_at=rec.observed_at, text=rec.payload),
            )
    return list(out.values())


def _safe_raw_evidence(stations: list[StationObs], cwa: FeedResult) -> list[RawEvidence]:
    """Evidence is for display only: a failure here must not suppress the cycle's colors."""
    try:
        return raw_evidence(stations, cwa)
    except Exception:
        LOG.exception("building raw evidence failed; serving the cycle without it")
        return []


def assigned_stations(segments: list[SegmentInfo]) -> list[str]:
    seen: dict[str, None] = {}
    for seg in segments:
        for icao in seg.stations:
            seen.setdefault(icao, None)
    return list(seen)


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
    feed: FeedName,
    result: FeedResult,
    previous: CycleResult | None,
    now: datetime,
    fetched_by: datetime | None = None,
    source: str = "live",
) -> FeedStatus:
    """`fetched_by` is the clock after all fetches. Feeds are fetched one after another,
    so a live fetch can be stamped after the cycle's `now`; a time inside [now, fetched_by]
    is dated `now` (slightly older, so cautious). Beyond that it is still "future" (stale).
    """
    last_success = result.fetched_at if result.ok else None
    if last_success is not None and fetched_by is not None and now < last_success <= fetched_by:
        last_success = now
    if last_success is None and previous is not None:
        prev = next((f for f in previous.feeds if f.feed == feed), None)
        last_success = prev.last_success_at if prev else None
    age = (now - last_success).total_seconds() if last_success else None
    return status_from_age(
        feed,
        ok=result.ok,
        last_success_at=last_success,
        error=result.error,
        age_s=age,
        source=source,
    )


def status_from_age(
    feed: FeedName,
    *,
    ok: bool,
    last_success_at: datetime | None,
    error: str | None,
    age_s: float | None,
    source: str = "live",
) -> FeedStatus:
    """stale = not ok, or age over the feed's limit, or a timestamp from the future.

    `source` is the cycle's mode: only "replay" widens the traffic limit (ADR 0006)."""
    if age_s is not None and age_s < 0 and age_s >= -th.FUTURE_AGE_TOLERANCE_S:
        age_s = 0.0
    limit_s = th.feed_max_age_s(feed, source)
    stale = (
        (not ok)
        or age_s is None
        or age_s < 0  # beyond the tolerance: a timestamp from the future is not fresh
        or age_s > limit_s
    )
    return FeedStatus(
        feed=feed,
        ok=ok,
        last_success_at=last_success_at,
        age_s=age_s,
        stale=stale,
        error=None if ok else (error or "feed failed"),
        max_age_s=limit_s,  # the client judges with the same limit (ADR 0006)
        limit_text=th.feed_limit_text(feed, source),
    )


def feed_status(
    feed: FeedName,
    *,
    ok: bool,
    last_success_at: datetime | None,
    error: str | None,
    now: datetime,
    source: str = "live",
) -> FeedStatus:
    age = (now - last_success_at).total_seconds() if last_success_at else None
    return status_from_age(
        feed, ok=ok, last_success_at=last_success_at, error=error, age_s=age, source=source
    )


def reage(result: CycleResult, wall_now: datetime) -> list[FeedStatus]:
    """Feed statuses aged for a reader: (valid_at - t) + (wall_now - written_at).

    In live mode valid_at == written_at so this is plain `wall_now - t`. In replay the first
    term is replay-time age at the cycle and the second is real time elapsed since. Limits
    follow the stored cycle's `source` (replay adds the traffic allowance, ADR 0006).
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
                f.feed,
                ok=f.ok,
                last_success_at=f.last_success_at,
                error=f.error,
                age_s=age,
                source=result.source,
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


def segment_status(
    segment: SegmentInfo,
    stations: list[StationObs],
    feeds: list[FeedStatus],
    *,
    at: datetime,
    source: str = "live",
    geometry: CorridorGeometry | None = None,
    cwa: list[tuple[str, object]] | None = None,
) -> SegmentStatus:
    """One segment's status at cycle time `at`. Any exception -> red NO_DATA (rule 2).

    `cwa` is None when the CWA feed failed; `geometry` None means no segment line is
    known. Either makes the thunderstorm check incomplete, so red NO_DATA."""
    try:
        fresh = segment_freshness(segment, stations, feeds, at=at, source=source)
        traffic = traffic_hits(feeds, at=at, source=source)
        geometry = geometry or CorridorGeometry()
        storm = thunderstorm_distance(
            geometry.lines.get(segment.segment_id),
            cwa_features=cwa,
            stations=stations,
            station_locations=geometry.station_locations,
            at=at,
        )
        status = evaluate_segment(
            segment,
            stations,
            valid_at=at,
            data_at=at,
            traffic_color=combine(traffic),
            p_below_limits=None,  # M5 adds the weather model
            # A measured storm keeps its real TS_WITHIN_20 reason even when coverage is
            # incomplete; the incompleteness is still red NO_DATA via problem_hits.
            hazards_checked=storm.checked or storm.distance_mi is not None,
            thunderstorm_distance_mi=storm.distance_mi,
            freshness_hits=[*fresh.hits, *problem_hits(storm)],
        )
        missing = sorted(set(status.missing_stations) | set(fresh.missing_stations))
        # Re-validate through the contract: it re-checks color == worst(components, hits).
        return SegmentStatus.model_validate(
            {
                **status.model_dump(mode="python"),
                "hits": [*status.hits, *traffic],
                "missing_stations": missing,
            }
        )
    except Exception as exc:  # unknown = red, never green
        LOG.exception("segment %s pipeline failed", segment.segment_id)
        return missing_status(segment, at, f"pipeline failed: {type(exc).__name__}")


def _flights(
    data_dir: Path, now: datetime, statuses: list[SegmentStatus]
) -> tuple[list[Flight], str | None]:
    """The day's SIM flights at their own ETAs. If the schedule cannot be built at all the
    result says so (`flights_error`) instead of looking like an empty day; one bad flight is
    red inside `build_flights`. Flights never change the segment colors."""
    try:
        return build_flights(now, load_routes(data_dir), statuses), None
    except Exception as exc:
        LOG.exception("building the SIM schedule failed")
        return [], f"flight schedule failed: {type(exc).__name__}"


def run_cycle(
    source: Source,
    clock: Clock,
    segments: list[SegmentInfo] | None = None,
    previous: CycleResult | None = None,
    *,
    source_kind: Literal["live", "replay"],
    replay_date: str | None = None,
    data_dir: Path | None = None,
    wall_clock: Clock | None = None,
    geometry: CorridorGeometry | None = None,
) -> CycleResult:
    """`source_kind` is required: it picks the freshness limits (replay traffic gets the
    ADR 0006 allowance). A LiveSource is always judged live, whatever the caller says."""
    if isinstance(source, LiveSource) and source_kind != "live":
        LOG.warning("run_cycle: a LiveSource was labeled %r; judging it as live", source_kind)
        source_kind = "live"
    now = clock.now()
    written_at = (wall_clock or clock).now()
    if segments is None:
        segments = load_segments(data_dir or get_settings().data_dir)
    if geometry is None:
        geometry = load_geometry(data_dir or get_settings().data_dir)
    results = {feed: _fetch(source, feed, now) for feed in FEEDS}
    fetched_by = clock.now()
    feeds = [
        _feed_status(feed, results[feed], previous, now, fetched_by, source_kind) for feed in FEEDS
    ]
    stations = [_station_obs(icao, results["metar"], now) for icao in assigned_stations(segments)]
    cwa = cwa_features(results["cwa"])
    statuses = [
        segment_status(seg, stations, feeds, at=now, source=source_kind, geometry=geometry, cwa=cwa)
        for seg in segments
    ]
    flights, flights_error = _flights(data_dir or get_settings().data_dir, now, statuses)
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
        raw_records=_safe_raw_evidence(stations, results["cwa"]),
        flights=flights,
        flights_error=flights_error,
    )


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
