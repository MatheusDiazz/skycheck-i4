"""aviationweather.gov Data API: METAR, TAF, PIREP, CWA, G-AIRMET (docs/data-sources.md).

Limits: custom User-Agent, at most 100 requests/min (we cap at 90). Only the worker (or the
recorder job) calls this. Parsers are pure functions of a `RawFetch`, so replay uses them too.

Failure semantics (AGENTS.md §1 rule 2): an unparseable body, a non-200, a 429, or an EMPTY
METAR/TAF/G-AIRMET answer is `ok=False` (G-AIRMET is CONUS-wide and always has freezing-level
entries, so empty means outage). Empty is only a valid answer for PIREP/CWA, where
"nothing issued" is real information.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from skycheck.clock import Clock
from skycheck.contracts import FeedName
from skycheck.ingest.http import HttpFetcher, RateLimiter
from skycheck.ingest.raw import RawFetch, parse_utc
from skycheck.ingest.source import FeedResult, RawRecord

LOG = logging.getLogger(__name__)

BASE_URL = "https://aviationweather.gov/api/data"
BBOX = (27.5, -82.8, 28.9, -80.4)  # south, west, north, east
STATIONS = ("KTPA", "KLAL", "KISM", "KMCO", "KORL", "KMLB", "KTIX", "KGIF", "KBOW")
WEATHER_FEEDS: tuple[FeedName, ...] = ("metar", "taf", "pirep", "cwa", "gairmet")
MAX_REQUESTS_PER_MIN = 90  # the documented limit is 100


def request_for(feed: FeedName) -> tuple[str, dict[str, str | int]]:
    ids = ",".join(STATIONS)
    bbox = ",".join(str(x) for x in BBOX)
    if feed == "metar":
        return f"{BASE_URL}/metar", {"ids": ids, "format": "json", "hours": 2}
    if feed == "taf":
        return f"{BASE_URL}/taf", {"ids": ids, "format": "json"}
    if feed == "pirep":
        return f"{BASE_URL}/pirep", {"bbox": bbox, "age": 3, "format": "geojson"}
    if feed == "cwa":
        return f"{BASE_URL}/cwa", {"hazard": "ts", "format": "geojson"}
    if feed == "gairmet":  # all hazards; the rules code picks the ones it needs
        return f"{BASE_URL}/gairmet", {"format": "geojson"}
    raise ValueError(f"not an aviationweather feed: {feed}")


class AviationWeatherClient:
    def __init__(self, client: httpx.Client, clock: Clock) -> None:
        self._http = HttpFetcher(
            client, clock, RateLimiter(MAX_REQUESTS_PER_MIN, 60, clock), name="aviationweather"
        )

    def fetch(self, feed: FeedName) -> RawFetch:
        url, params = request_for(feed)
        return self._http.get(feed, url, params)


# ------------------------------------------------------------------ parsing helpers
def to_dt(value: Any) -> datetime | None:
    """Epoch seconds or ISO string -> aware UTC; anything else -> None (never guessed)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return parse_utc(value)
        except ValueError:
            return None
    return None


def _first_dt(props: dict[str, Any], keys: tuple[str, ...]) -> datetime | None:
    for k in keys:
        dt = to_dt(props.get(k))
        if dt is not None:
            return dt
    return None


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def _fail(raw: RawFetch, error: str) -> FeedResult:
    return FeedResult(feed=raw.feed, ok=False, fetched_at=raw.fetched_at, error=error)


def _load(raw: RawFetch) -> tuple[Any, FeedResult | None]:
    """Decode a RawFetch body. Returns (data, None) or (None, failure)."""
    if not raw.ok:
        return None, _fail(raw, raw.error or "fetch failed")
    try:
        return json.loads(raw.payload or ""), None
    except json.JSONDecodeError as exc:
        return None, _fail(raw, f"{raw.feed}: response is not JSON ({exc.msg})")


def _compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _entries(
    raw: RawFetch,
    data: Any,
    make: Callable[[dict[str, Any]], RawRecord | None],
    *,
    empty_is_failure: bool,
    skipped_is_failure: bool = False,
) -> FeedResult:
    if not isinstance(data, list):
        return _fail(raw, f"{raw.feed}: expected a JSON list, got {type(data).__name__}")
    if not data and empty_is_failure:
        return _fail(raw, f"{raw.feed}: empty response (no reports at all)")
    seen: dict[str, RawRecord] = {}
    skipped = 0
    for entry in data:
        rec = make(entry) if isinstance(entry, dict) else None
        if rec is None:
            skipped += 1
            continue
        seen.setdefault(rec.ref, rec)
    if skipped:
        LOG.warning("%s: skipped %d malformed entries of %d", raw.feed, skipped, len(data))
        if skipped_is_failure:
            return _fail(raw, f"{raw.feed}: {skipped} of {len(data)} entries unreadable")
    if data and not seen:
        return _fail(raw, f"{raw.feed}: {len(data)} entries, none parseable")
    return FeedResult(
        feed=raw.feed, ok=True, fetched_at=raw.fetched_at, records=list(seen.values())
    )


def _with_missing(res: FeedResult) -> FeedResult:
    """Record which assigned stations the answer did not contain (shown as MISSING)."""
    if not res.ok:
        return res
    present = {r.ref.split(":")[1] for r in res.records}
    missing = tuple(s for s in STATIONS if s not in present)
    return dataclasses.replace(res, missing_stations=missing)


# ------------------------------------------------------------------ METAR / TAF (JSON lists)
def parse_metar(raw: RawFetch) -> FeedResult:
    data, err = _load(raw)
    if err:
        return err

    def make(e: dict[str, Any]) -> RawRecord | None:
        icao = e.get("icaoId")
        obs = _first_dt(e, ("obsTime", "reportTime"))
        if not isinstance(icao, str) or len(icao) != 4 or obs is None:
            return None
        # Fields like visib/clouds stay exactly as received; freshness decides what missing means.
        return RawRecord("metar", f"metar:{icao}:{obs:%Y%m%d%H%M}Z", obs, _compact(e))

    return _with_missing(_entries(raw, data, make, empty_is_failure=True))


def parse_taf(raw: RawFetch) -> FeedResult:
    data, err = _load(raw)
    if err:
        return err

    def make(e: dict[str, Any]) -> RawRecord | None:
        icao = e.get("icaoId")
        issued = _first_dt(e, ("issueTime", "bulletinTime"))
        if not isinstance(icao, str) or len(icao) != 4 or issued is None:
            return None
        return RawRecord("taf", f"taf:{icao}:{issued:%Y%m%d%H%M}Z", issued, _compact(e))

    return _with_missing(_entries(raw, data, make, empty_is_failure=True))


# ------------------------------------------------------------------ GeoJSON feeds
def _features(
    raw: RawFetch,
    make: Callable[[dict[str, Any]], RawRecord | None],
    *,
    empty_is_failure: bool = False,
    skipped_is_failure: bool = False,
) -> FeedResult:
    data, err = _load(raw)
    if err:
        return err
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        return _fail(raw, f"{raw.feed}: not a GeoJSON FeatureCollection")
    return _entries(
        raw,
        data["features"],
        make,
        empty_is_failure=empty_is_failure,
        skipped_is_failure=skipped_is_failure,
    )


def parse_pirep(raw: RawFetch) -> FeedResult:
    def make(f: dict[str, Any]) -> RawRecord | None:
        props = f.get("properties")
        if not isinstance(props, dict) or not isinstance(props.get("rawOb"), str):
            return None
        obs = _first_dt(props, ("obsTime", "receiptTime"))
        if obs is None:
            return None
        return RawRecord("pirep", f"pirep:{_digest(props['rawOb'])}", obs, _compact(f))

    return _features(raw, make)


def parse_cwa(raw: RawFetch) -> FeedResult:
    def make(f: dict[str, Any]) -> RawRecord | None:
        # Every feature object is kept, even with null/odd properties (valid GeoJSON):
        # core/hazards.py decides whether it can be measured, and NO_DATA if not (ADR 0007).
        props = f.get("properties")
        props = props if isinstance(props, dict) else {}
        # CWA property names could not be verified (none were active); fall back to fetch time.
        when = _first_dt(props, ("issueTime", "validTimeFrom", "receiptTime", "obsTime"))
        return RawRecord("cwa", f"cwa:{_digest(f)}", when or raw.fetched_at, _compact(f))

    # A thunderstorm area we cannot read must never be silently dropped (rule 2): any
    # non-object entry fails the whole CWA feed, so every segment is red NO_DATA.
    return _features(raw, make, skipped_is_failure=True)


def parse_gairmet(raw: RawFetch) -> FeedResult:
    def make(f: dict[str, Any]) -> RawRecord | None:
        props = f.get("properties")
        if not isinstance(props, dict) or not isinstance(props.get("hazard"), str):
            return None
        issued = _first_dt(props, ("issueTime", "receiptTime"))
        if issued is None:
            return None
        return RawRecord("gairmet", f"gairmet:{props['hazard']}:{_digest(f)}", issued, _compact(f))

    # Unlike PIREP/CWA, an empty G-AIRMET answer is NOT "nothing issued": the product is
    # CONUS-wide and freezing-level G-AIRMETs are always issued, so HTTP 200 with zero
    # features means an upstream outage. Fail (safety rule 2), never "no hazards".
    return _features(raw, make, empty_is_failure=True)


PARSERS: dict[str, Callable[[RawFetch], FeedResult]] = {
    "metar": parse_metar,
    "taf": parse_taf,
    "pirep": parse_pirep,
    "cwa": parse_cwa,
    "gairmet": parse_gairmet,
}


def parse(raw: RawFetch) -> FeedResult:
    return PARSERS[raw.feed](raw)


__all__ = [
    "BBOX",
    "STATIONS",
    "WEATHER_FEEDS",
    "AviationWeatherClient",
    "parse",
    "parse_cwa",
    "parse_gairmet",
    "parse_metar",
    "parse_pirep",
    "parse_taf",
    "request_for",
]
