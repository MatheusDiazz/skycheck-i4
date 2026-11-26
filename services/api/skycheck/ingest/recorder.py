"""Raw feed recorder. THE highest-priority M0 job: OpenSky keeps only 1 h of history for us.

    python -m skycheck.ingest.recorder [--once] [--duration SECONDS]
        [--traffic-interval 60] [--weather-interval 300] [--out PATH_OR_GS_URI]

Writes `<out>/YYYY-MM-DD/<feed>/<HHMMSS>Z.json.gz` (gzip'd JSON: raw payload plus fetched_at,
ok, error, http_status, url). `ReplaySource` reads exactly this layout. A failed fetch is
recorded too (ok=false + error), so a replayed outage looks like the real outage.

Deployed as a Cloud Run job (infra lane): `--duration 600` polling every 60 s, started by
Cloud Scheduler every 10 min. No threads, no state on disk. One log line per fetch.
Stays inside the limits: aviationweather 5 requests per weather cycle (limit 100/min) and
OpenSky at most `86400 / daily_credits` seconds apart (400 credits anonymous, 4,000 registered).
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from skycheck.clock import Clock, SystemClock
from skycheck.config import get_settings
from skycheck.contracts import FeedName
from skycheck.ingest.aviationweather import WEATHER_FEEDS
from skycheck.ingest.raw import RawFetch, failed
from skycheck.ingest.sources import LiveSource
from skycheck.ingest.storage import Storage, encode, key_for, open_storage

LOG = logging.getLogger("skycheck.recorder")

RECORDED_FEEDS: tuple[FeedName, ...] = (*WEATHER_FEEDS, "traffic")


@dataclass(frozen=True)
class Outcome:
    feed: FeedName
    ok: bool
    where: str | None  # None when the write itself failed


def record_feed(source: LiveSource, storage: Storage, feed: FeedName) -> Outcome:
    """Fetch one feed and store the raw result. Never raises: errors are recorded or logged."""
    try:
        raw = source.fetch_raw(feed)
    except Exception as exc:  # keep recording the other feeds
        raw = failed(
            feed, "", source.clock.now(), f"{feed}: unexpected {type(exc).__name__}: {exc}"
        )
    return store(storage, raw)


def store(storage: Storage, raw: RawFetch) -> Outcome:
    try:
        where = storage.write(key_for(raw.feed, raw.fetched_at), encode(raw))
    except Exception as exc:
        LOG.error("fetch feed=%s ok=%s: could not write recording: %s", raw.feed, raw.ok, exc)
        return Outcome(raw.feed, raw.ok, None)
    size = len(raw.payload or "")
    if raw.ok:
        LOG.info(
            "fetch feed=%s ok=True status=%s bytes=%d -> %s", raw.feed, raw.http_status, size, where
        )
    else:
        LOG.warning(
            "fetch feed=%s ok=False status=%s error=%s -> %s",
            raw.feed,
            raw.http_status,
            raw.error,
            where,
        )
    return Outcome(raw.feed, raw.ok, where)


def run(
    source: LiveSource,
    storage: Storage,
    clock: Clock,
    *,
    once: bool = False,
    duration: float | None = None,
    traffic_interval: float = 60.0,
    weather_interval: float = 300.0,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Outcome]:
    min_traffic = 86400.0 / source.opensky.daily_credits
    if traffic_interval < min_traffic:
        LOG.warning(
            "traffic interval %.0fs exceeds the OpenSky budget (%d credits/day, %s); using %.0fs",
            traffic_interval,
            source.opensky.daily_credits,
            "authenticated" if source.opensky.authenticated else "anonymous",
            min_traffic,
        )
        traffic_interval = min_traffic
    interval: dict[FeedName, float] = {f: weather_interval for f in WEATHER_FEEDS}
    interval["traffic"] = traffic_interval
    start = clock.now()
    end = start + timedelta(seconds=duration) if duration is not None else None
    next_due: dict[FeedName, datetime] = {f: start for f in RECORDED_FEEDS}
    outcomes: list[Outcome] = []
    while True:
        now = clock.now()
        for feed in RECORDED_FEEDS:
            if next_due[feed] <= now:
                outcomes.append(record_feed(source, storage, feed))
                next_due[feed] = now + timedelta(seconds=interval[feed])
        if once:
            break
        upcoming = min(next_due.values())
        if end is not None and upcoming >= end:
            break
        sleep(max(0.0, (upcoming - clock.now()).total_seconds()))
    return outcomes


def feeds_without_success(outcomes: Sequence[Outcome]) -> list[FeedName]:
    """Feeds with zero recorded successful fetches over the run (a full-run outage)."""
    return [
        f
        for f in RECORDED_FEEDS
        if not any(o.feed == f and o.ok and o.where is not None for o in outcomes)
    ]


def exit_code(outcomes: Sequence[Outcome]) -> int:
    """Non-zero when any feed never succeeded, so the Cloud Run job shows as failed."""
    dead = feeds_without_success(outcomes)
    if dead:
        LOG.error("recording run FAILED: no successful fetch for feed(s): %s", ", ".join(dead))
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m skycheck.ingest.recorder", description=__doc__)
    ap.add_argument("--once", action="store_true", help="fetch every feed once and exit")
    ap.add_argument("--duration", type=float, default=None, help="stop after this many seconds")
    ap.add_argument("--traffic-interval", type=float, default=60.0)
    ap.add_argument("--weather-interval", type=float, default=300.0)
    ap.add_argument(
        "--out",
        default=None,
        help="directory or gs://bucket/prefix (default: <repo>/data/recordings)",
    )
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # keep it to one line per fetch

    settings = get_settings()
    out = args.out or str(Path(settings.data_dir) / "recordings")
    clock = SystemClock()
    source = LiveSource.from_settings(settings, clock)
    storage = open_storage(out)
    LOG.info(
        "recording to %s (once=%s duration=%s traffic=%ss weather=%ss opensky=%s)",
        out,
        args.once,
        args.duration,
        args.traffic_interval,
        args.weather_interval,
        "authenticated" if source.opensky.authenticated else "anonymous",
    )
    try:
        outcomes = run(
            source,
            storage,
            clock,
            once=args.once,
            duration=args.duration,
            traffic_interval=args.traffic_interval,
            weather_interval=args.weather_interval,
        )
    except KeyboardInterrupt:
        LOG.info("interrupted")
        return 0
    wrote = sum(1 for o in outcomes if o.where is not None)
    good = sum(1 for o in outcomes if o.ok and o.where is not None)
    LOG.info("done: %d fetches, %d written, %d ok", len(outcomes), wrote, good)
    return exit_code(outcomes)


if __name__ == "__main__":
    sys.exit(main())
