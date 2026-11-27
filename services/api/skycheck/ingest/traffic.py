"""Traffic tracks for the corridor map (M6): state vectors -> `TrafficTrack`s.

Input is the OpenSky-format state vectors the traffic feed stores (`ingest/opensky.py`; the
adsb.lol demo-day pack uses the same layout). What this module does, and nothing more:

  * keep aircraft inside the corridor box (`BBOX`), airborne, below `TRAFFIC_MAX_ALT_FT`;
  * build `positions` = the last `TRAFFIC_HISTORY_S` of fixes from several snapshots;
  * fill `predicted` from the learned trajectory model (2-10 min). When the model is missing,
    fails or has too little history, `predicted` stays [] (dead reckoning is added by the
    conflict code in `core/`, which also decides every alert; this module decides nothing);
  * bound the payload (`TRAFFIC_MAX_TRACKS`, nearest the corridor first, ties by icao24).

A failed feed never reaches here as "no aircraft": the cycle checks the feed status first and
marks traffic red NO_DATA. Pure and deterministic for the same input.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from skycheck.contracts import PredictedPoint, TrackPoint, TrafficTrack
from skycheck.core import thresholds as th
from skycheck.core.conflict import dead_reckon
from skycheck.core.geo import point_to_polyline_mi
from skycheck.ingest.aviationweather import BBOX
from skycheck.ingest.source import FeedResult
from skycheck.ml.trajectory_model import TrajectoryModel

LOG = logging.getLogger(__name__)

M_TO_FT = 3.280839895
ADSB_LOL_SOURCE = "adsb.lol globe_history (© adsb.lol contributors, ODbL)"
OPENSKY_SOURCE = "OpenSky Network"
Predictor = Callable[[Sequence[TrackPoint]], list[PredictedPoint]]


@dataclass(frozen=True)
class Fix:
    icao24: str
    callsign: str | None
    point: TrackPoint
    on_ground: bool


def _num(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _ts(v: object) -> datetime | None:
    n = _num(v)
    return datetime.fromtimestamp(n, UTC) if n is not None and n > 0 else None


def parse_fix(payload: str, snapshot_time: datetime) -> Fix | None:
    """One stored state vector -> a fix, or None when it has no usable position/time."""
    try:
        s = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(s, list) or len(s) < 9 or not isinstance(s[0], str):
        return None
    lon, lat = _num(s[5]), _num(s[6])
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    t = _ts(s[3]) or _ts(s[4]) or snapshot_time
    alt_m = _num(s[7])
    if alt_m is None and len(s) > 13:
        alt_m = _num(s[13])
    call = s[1].strip() if isinstance(s[1], str) and s[1].strip() else None
    return Fix(
        icao24=s[0],
        callsign=call,
        point=TrackPoint(lat=lat, lon=lon, alt_ft=None if alt_m is None else alt_m * M_TO_FT, t=t),
        on_ground=s[8] is True,
    )


def in_box(lat: float, lon: float) -> bool:
    south, west, north, east = BBOX
    return south <= lat <= north and west <= lon <= east


def fixes_of(result: FeedResult) -> list[Fix]:
    out: list[Fix] = []
    if not result.ok:
        return out
    for rec in result.records:
        fix = parse_fix(rec.payload, rec.observed_at)
        if fix is not None:
            out.append(fix)
    return out


@lru_cache(maxsize=2)
def _load_model(path: str) -> TrajectoryModel | None:
    """Loaded once per process. A bad artifact is logged once and means 'no learned model'."""
    try:
        return TrajectoryModel.load(path)
    except Exception:
        LOG.exception("trajectory model unavailable; predictions are left empty")
        return None


def trajectory_predictor(artifact: Path | str | None = None) -> Predictor | None:
    """A predictor that never raises: any model failure for a track gives []."""
    from skycheck.ml.trajectory_model import DEFAULT_ARTIFACT

    model = _load_model(str(artifact or DEFAULT_ARTIFACT))
    if model is None:
        return None

    def predict(points: Sequence[TrackPoint]) -> list[PredictedPoint]:
        try:
            return model.predict(points)
        except Exception as exc:  # NotEnoughHistory, TrajectoryModelError, anything else
            LOG.debug("no trajectory prediction (%s)", type(exc).__name__)
            return []

    return predict


def cautious_predictions(
    learned: Sequence[PredictedPoint], reckoned: Sequence[PredictedPoint]
) -> list[PredictedPoint]:
    """Learned and dead-reckoned points merged by time: at each time the point with the LARGER
    uncertainty radius is kept (the more cautious one; the learned radius is normally larger, so
    a learned point wins where it exists and dead reckoning fills in where the model has none).
    The conflict check (`core/conflict.py`) runs both predictors itself; this set is for display."""
    best: dict[datetime, PredictedPoint] = {}
    for p in [*reckoned, *learned]:
        cur = best.get(p.t)
        if cur is None or p.radius_mi >= cur.radius_mi:
            best[p.t] = p
    return [best[t] for t in sorted(best)]


def _learned(predictor: Predictor | None, points: Sequence[TrackPoint]) -> list[PredictedPoint]:
    """The learned prediction, or [] when there is no model or it fails (dead reckoning stays)."""
    if predictor is None:
        return []
    try:
        return list(predictor(points))
    except Exception as exc:
        LOG.warning("learned prediction failed (%s); dead reckoning only", type(exc).__name__)
        return []


def source_name(origin_url: str | None) -> str:
    return ADSB_LOL_SOURCE if origin_url and "adsb.lol" in origin_url else OPENSKY_SOURCE


def traffic_label(
    source_kind: str, origin_url: str | None, observed_at: datetime | None
) -> str | None:
    """The line shown beside the traffic layer (ADR 0001: the traffic date is always labeled)."""
    if source_kind == "live":
        return "OpenSky Network (live)"
    if observed_at is None:
        return None
    day = f"{observed_at.astimezone(UTC):%-d %b %Y}"
    if origin_url and "adsb.lol" in origin_url:
        return f"traffic recorded {day} (adsb.lol globe_history, © adsb.lol contributors, ODbL)"
    return f"traffic recorded {day} (OpenSky Network)"


def build_tracks(
    snapshots: Sequence[FeedResult],
    now: datetime,
    *,
    origin_url: str | None = None,
    previous: Sequence[TrafficTrack] = (),
    predictor: Predictor | None = None,
    lines: Mapping[str, Sequence[tuple[float, float]]] | None = None,
) -> list[TrafficTrack]:
    """Observed aircraft (sim=False) as of `now`, from the snapshots (oldest first) plus the
    positions of `previous` tracks (live mode keeps history that way)."""
    window_start = now - timedelta(seconds=th.TRAFFIC_HISTORY_S.value)
    by_icao: dict[str, dict[datetime, TrackPoint]] = {}
    calls: dict[str, str | None] = {}
    grounded: set[str] = set()
    for old in previous:
        if old.sim:
            continue
        calls[old.icao24] = old.callsign
        for p in old.positions:
            by_icao.setdefault(old.icao24, {})[p.t] = p
    for snap in snapshots:
        for fix in fixes_of(snap):
            if fix.point.t > now:
                continue  # a fix from the future is not "now"
            if fix.on_ground:
                grounded.add(fix.icao24)
            else:
                grounded.discard(fix.icao24)
            by_icao.setdefault(fix.icao24, {})[fix.point.t] = fix.point
            if fix.callsign:
                calls[fix.icao24] = fix.callsign
    ranked: list[tuple[float, str, list[TrackPoint]]] = []
    for icao, pts in by_icao.items():
        recent = sorted((p for p in pts.values() if window_start <= p.t <= now), key=lambda p: p.t)
        if not recent or icao in grounded:
            continue
        last = recent[-1]
        if not in_box(last.lat, last.lon):
            continue
        if last.alt_ft is not None and last.alt_ft > th.TRAFFIC_MAX_ALT_FT.value:
            continue
        dist = (
            min(point_to_polyline_mi(last.lat, last.lon, ln) for ln in lines.values())
            if lines
            else 0.0
        )
        ranked.append((dist, icao, recent))
    ranked.sort(key=lambda r: (r[0], r[1]))
    source = source_name(origin_url)
    out: list[TrafficTrack] = []
    for _, icao, recent in ranked[: int(th.TRAFFIC_MAX_TRACKS.value)]:
        out.append(
            TrafficTrack(
                icao24=icao,
                callsign=calls.get(icao),
                sim=False,
                positions=recent,
                predicted=cautious_predictions(_learned(predictor, recent), dead_reckon(recent)),
                source=source,
                observed_at=recent[-1].t,
            )
        )
    return out
