"""LiveSource and ReplaySource: the two implementations of the `Source` protocol.

Both go through the same parsers (`parse.parse_raw`), so replay behaves like live data,
including outages. Both support `disable(name)` / `enable(name)` for a whole feed
(`metar`, `traffic`, ...) and for a single station ICAO (`KLAL`).

Failure semantics (AGENTS.md §1 rule 2): a disabled feed returns `ok=False`. A disabled
station is removed from METAR/TAF records, so downstream sees it as MISSING (NO_DATA),
and `fetch_station` answers `ok=False` for it explicitly. Neither ever returns an empty
success.
"""

from __future__ import annotations

import logging
import re
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import httpx

from skycheck.clock import Clock
from skycheck.config import Settings, get_settings
from skycheck.contracts import FeedName
from skycheck.core import thresholds as th
from skycheck.ingest.aviationweather import STATIONS, AviationWeatherClient
from skycheck.ingest.opensky import OpenSkyClient
from skycheck.ingest.parse import parse_raw
from skycheck.ingest.raw import RawFetch
from skycheck.ingest.source import FeedResult, RawRecord, TrafficHistory
from skycheck.ingest.storage import Storage, decode, open_storage, parse_key

LOG = logging.getLogger(__name__)

FEEDS: tuple[str, ...] = get_args(FeedName)
STATION_FEEDS: tuple[FeedName, ...] = ("metar", "taf")  # records that belong to one station
ICAO_RE = re.compile(r"^[A-Z]{4}$")
LIVE_CACHE_TTL = timedelta(seconds=30)  # one real call per feed per cycle, however often asked


def replay_max_gap(feed: FeedName) -> timedelta:
    """No recording this close before `at` = an outage. Per feed, from core/thresholds.py."""
    if feed == "traffic":
        return timedelta(seconds=th.REPLAY_MAX_GAP_TRAFFIC.value)  # = TRAFFIC_MAX_AGE
    return timedelta(minutes=th.REPLAY_MAX_GAP_WEATHER.value)


def disabled_feed_result(feed: FeedName, at: datetime) -> FeedResult:
    return FeedResult(
        feed=feed, ok=False, fetched_at=at, error=f"{feed} feed disabled (simulated outage)"
    )


def station_of(rec: RawRecord) -> str | None:
    """`metar:KLAL:202611260735Z` -> `KLAL` (None for feeds that are not per-station)."""
    parts = rec.ref.split(":")
    if rec.feed in STATION_FEEDS and len(parts) >= 3:
        return parts[1]
    return None


class _Switches:
    """Shared outage simulation (demo step 5, safe-default tests)."""

    def __init__(self) -> None:
        self.disabled_feeds: set[str] = set()
        self.disabled_stations: set[str] = set()

    def _classify(self, name: str) -> tuple[str, str]:
        n = name.strip()
        if n.lower() in FEEDS:
            return "feed", n.lower()
        if ICAO_RE.match(n.upper()):
            return "station", n.upper()
        raise ValueError(f"unknown feed or station: {name!r}")

    def disable(self, name: str) -> None:
        kind, value = self._classify(name)
        (self.disabled_feeds if kind == "feed" else self.disabled_stations).add(value)
        LOG.warning("DISABLED %s %s (simulated outage)", kind, value)

    def enable(self, name: str) -> None:
        kind, value = self._classify(name)
        (self.disabled_feeds if kind == "feed" else self.disabled_stations).discard(value)
        LOG.info("enabled %s %s", kind, value)

    def _apply(self, result: FeedResult) -> FeedResult:
        if result.feed in self.disabled_feeds:
            return disabled_feed_result(result.feed, result.fetched_at)
        if not result.ok or not self.disabled_stations or result.feed not in STATION_FEEDS:
            return result
        kept = [r for r in result.records if station_of(r) not in self.disabled_stations]
        missing = tuple(
            s for s in STATIONS if s in result.missing_stations or s in self.disabled_stations
        )
        if not kept:  # never an empty success (rule 2)
            return FeedResult(
                feed=result.feed,
                ok=False,
                fetched_at=result.fetched_at,
                error="all stations disabled or missing",
                missing_stations=missing,
            )
        return FeedResult(
            feed=result.feed,
            ok=True,
            fetched_at=result.fetched_at,
            records=kept,
            missing_stations=missing,
        )

    def switch_state(self) -> tuple[list[str], list[str]]:
        """(disabled feeds, disabled stations), sorted."""
        return sorted(self.disabled_feeds), sorted(self.disabled_stations)

    def apply_switches(self, feeds: list[str], stations: list[str]) -> None:
        """Make the disabled sets exactly these (state loaded from the shared store)."""
        self.disabled_feeds = {f.lower() for f in feeds}
        self.disabled_stations = {s.upper() for s in stations}

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:  # pragma: no cover - overridden
        raise NotImplementedError

    def fetch_station(self, feed: FeedName, icao: str, at: datetime) -> FeedResult:
        """Records of one station. Disabled or absent station -> ok=False with the reason."""
        icao = icao.upper()
        whole = self.fetch(feed, at)
        if not whole.ok:
            return whole
        if icao in self.disabled_stations:
            return FeedResult(
                feed=feed,
                ok=False,
                fetched_at=whole.fetched_at,
                error=f"station {icao} disabled (simulated outage)",
            )
        recs = [r for r in whole.records if station_of(r) == icao]
        if not recs:
            return FeedResult(
                feed=feed,
                ok=False,
                fetched_at=whole.fetched_at,
                error=f"no {feed} report for station {icao}",
            )
        return FeedResult(feed=feed, ok=True, fetched_at=whole.fetched_at, records=recs)


def airspace_result(data_dir: Path, at: datetime) -> FeedResult:
    """The airspace layer is static: the committed, clipped FAA file (never fetched live)."""
    path = data_dir / "corridor" / "airspace.geojson"
    try:
        text = path.read_text()
    except OSError as exc:
        return FeedResult(
            feed="airspace", ok=False, fetched_at=at, error=f"airspace file unreadable: {exc}"
        )
    rec = RawRecord("airspace", "airspace:corridor", at, text)
    return FeedResult(feed="airspace", ok=True, fetched_at=at, records=[rec])


Switchable = _Switches  # public name for isinstance checks (switch persistence)


class LiveSource(_Switches):
    """Calls the real feeds. Worker/recorder only (AGENTS.md §11)."""

    def __init__(
        self,
        clock: Clock,
        client: httpx.Client | None = None,
        *,
        user_agent: str = "SkyCheck-I4-prototype",
        opensky_client_id: str | None = None,
        opensky_client_secret: str | None = None,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.clock = clock
        self._http = client or make_client(user_agent)
        self.weather = AviationWeatherClient(self._http, clock)
        self.opensky = OpenSkyClient(self._http, clock, opensky_client_id, opensky_client_secret)
        self._data_dir = data_dir or get_settings().data_dir
        self._cache: dict[FeedName, tuple[datetime, FeedResult]] = {}

    @classmethod
    def from_settings(cls, settings: Settings, clock: Clock) -> LiveSource:
        secret = settings.opensky_client_secret
        return cls(
            clock,
            user_agent=settings.feed_user_agent,
            opensky_client_id=settings.opensky_client_id,
            opensky_client_secret=secret.get_secret_value() if secret else None,
            data_dir=settings.data_dir,
        )

    def fetch_raw(self, feed: FeedName) -> RawFetch:
        if feed == "traffic":
            return self.opensky.fetch()
        return self.weather.fetch(feed)

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        """`at` is ignored: live means now. (Replay is the time-travelling source.)"""
        if feed in self.disabled_feeds:
            return disabled_feed_result(feed, self.clock.now())
        now = self.clock.now()
        cached = self._cache.get(feed)
        if cached and now - cached[0] < LIVE_CACHE_TTL:
            return self._apply(cached[1])
        if feed == "airspace":
            result = airspace_result(self._data_dir, now)
        else:
            try:
                result = parse_raw(self.fetch_raw(feed))
            except Exception as exc:  # a bug in one feed must not look like "no data, fine"
                LOG.exception("live fetch of %s crashed", feed)
                result = FeedResult(
                    feed=feed,
                    ok=False,
                    fetched_at=now,
                    error=f"{feed}: unexpected {type(exc).__name__}: {exc}",
                )
        self._cache[feed] = (now, result)
        return self._apply(result)

    def traffic_history(self, at: datetime, span_s: float) -> TrafficHistory:
        """Live: the worker is stateless, so history is just the current snapshot (the cycle adds
        the previous CycleResult's positions). `at` and `span_s` are ignored."""
        del span_s
        res = self.fetch("traffic", at)
        return TrafficHistory(snapshots=[res] if res.ok else [])


class ReplaySource(_Switches):
    """Reads recordings written by `ingest/recorder.py` (local directory or gs:// URI)."""

    def __init__(
        self,
        location: str | Path | Storage,
        *,
        max_gap: timedelta | None = None,  # None: per-feed gap from thresholds.py
        data_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.storage: Storage = (
            open_storage(location) if isinstance(location, str | Path) else location
        )
        self.max_gap = max_gap
        self._data_dir = data_dir or get_settings().data_dir
        self._index: dict[tuple[str, str], list[tuple[datetime, str]]] = {}
        self._decoded: OrderedDict[str, RawFetch] = OrderedDict()

    def refresh(self) -> None:
        """Forget cached listings (use if recordings are still being written)."""
        self._index.clear()

    def _keys(self, date: str, feed: FeedName) -> list[tuple[datetime, str]]:
        if (date, feed) not in self._index:
            found: list[tuple[datetime, str]] = []
            for key in self.storage.list(f"{date}/{feed}/"):
                parsed = parse_key(key)
                if parsed:
                    found.append((parsed[2], key))
            self._index[(date, feed)] = sorted(found)
        return self._index[(date, feed)]

    def _load(self, key: str) -> RawFetch:
        if key in self._decoded:
            self._decoded.move_to_end(key)
            return self._decoded[key]
        raw = decode(self.storage.read(key))
        self._decoded[key] = raw
        if len(self._decoded) > 64:
            self._decoded.popitem(last=False)
        return raw

    def dates(self) -> list[str]:
        """Recorded UTC days (YYYY-MM-DD), sorted."""
        days = {k.split("/", 1)[0] for k in self.storage.list("")}
        return sorted(d for d in days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))

    def first_snapshot_time(self, date: str, feeds: tuple[FeedName, ...]) -> datetime | None:
        """Earliest moment at which every feed in `feeds` has a recording that day."""
        firsts = [self._keys(date, f)[:1] for f in feeds]
        if not all(firsts):
            return None
        return max(f[0][0] for f in firsts)

    def latest_before(self, feed: FeedName, at: datetime) -> tuple[datetime, str] | None:
        candidates: list[tuple[datetime, str]] = []
        at = at.astimezone(UTC)  # day folders are UTC dates
        for day in (at, at - timedelta(days=1)):
            candidates += [k for k in self._keys(f"{day:%Y-%m-%d}", feed) if k[0] <= at]
        return max(candidates) if candidates else None

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        if at.tzinfo is None:
            raise ValueError("`at` must be timezone-aware")
        if feed in self.disabled_feeds:
            return disabled_feed_result(feed, at)
        if feed == "airspace":
            return self._apply(airspace_result(self._data_dir, at))
        found = self.latest_before(feed, at)
        if found is None:
            return FeedResult(
                feed=feed,
                ok=False,
                fetched_at=at,
                error=f"no {feed} recording at or before {at:%Y-%m-%d %H:%M}Z",
            )
        when, key = found
        if at - when > (self.max_gap or replay_max_gap(feed)):
            age_min = (at - when).total_seconds() / 60
            return FeedResult(
                feed=feed,
                ok=False,
                fetched_at=when,
                error=f"{feed}: recording gap, latest snapshot is {age_min:.0f} min old",
            )
        try:
            result = parse_raw(self._load(key))
        except Exception as exc:  # unreadable/corrupt file is a failure, never "empty"
            LOG.exception("replay of %s failed", key)
            result = FeedResult(
                feed=feed,
                ok=False,
                fetched_at=when,
                error=f"{feed}: unreadable recording {key}: {type(exc).__name__}",
            )
        return self._apply(result)

    def traffic_history(self, at: datetime, span_s: float) -> TrafficHistory:
        """Recorded traffic snapshots in [at - span_s, at], oldest first. Unreadable ones are
        skipped (the newest snapshot's own health is judged by `fetch`, not here)."""
        if at.tzinfo is None:
            raise ValueError("`at` must be timezone-aware")
        if "traffic" in self.disabled_feeds:
            return TrafficHistory(snapshots=[])
        at = at.astimezone(UTC)
        lo = at - timedelta(seconds=span_s)
        keys: list[tuple[datetime, str]] = []
        for day in {at, lo}:
            keys += [k for k in self._keys(f"{day:%Y-%m-%d}", "traffic") if lo <= k[0] <= at]
        out: list[FeedResult] = []
        origin: str | None = None
        for _, key in sorted(set(keys)):
            try:
                raw = self._load(key)
                res = parse_raw(raw)
            except Exception:
                LOG.exception("replay of traffic history %s failed", key)
                continue
            if res.ok:
                out.append(res)
                origin = raw.url
        return TrafficHistory(snapshots=out, origin_url=origin)


def make_client(user_agent: str) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": user_agent, "Accept": "application/json"},
        timeout=20.0,
        follow_redirects=True,
    )
