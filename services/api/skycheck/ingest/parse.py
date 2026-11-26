"""One entry point from a `RawFetch` to a `FeedResult`, shared by live fetches and replay."""

from __future__ import annotations

from skycheck.ingest import aviationweather, opensky
from skycheck.ingest.raw import RawFetch
from skycheck.ingest.source import FeedResult


def parse_raw(raw: RawFetch) -> FeedResult:
    if not raw.ok:
        return FeedResult(
            feed=raw.feed, ok=False, fetched_at=raw.fetched_at, error=raw.error or "fetch failed"
        )
    if raw.feed == "traffic":
        return opensky.parse_states(raw)
    if raw.feed in aviationweather.PARSERS:
        return aviationweather.parse(raw)
    return FeedResult(
        feed=raw.feed, ok=False, fetched_at=raw.fetched_at, error=f"no parser for feed {raw.feed}"
    )
