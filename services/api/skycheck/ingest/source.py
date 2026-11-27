"""The Source protocol: every feed is read through this (AGENTS.md §3, §6).

`LiveSource` calls the real feeds (worker only). `ReplaySource` reads recordings.
Both return `FeedResult`, never a bare empty list: a failure must be explicit so
downstream code can mark segments NO_DATA (safety rule 2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from skycheck.contracts import FeedName


@dataclass(frozen=True)
class RawRecord:
    """One raw record as received, kept for evidence (`raw_ref`)."""

    feed: FeedName
    ref: str
    observed_at: datetime
    payload: str  # original text or JSON, unmodified


@dataclass(frozen=True)
class FeedResult:
    feed: FeedName
    ok: bool
    fetched_at: datetime
    records: list[RawRecord] = field(default_factory=list)
    error: str | None = None
    # Station feeds (metar, taf): assigned stations absent from the answer or disabled.
    # Downstream marks these MISSING (NO_DATA), never "fine".
    missing_stations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.ok and self.records:
            raise ValueError("a failed FeedResult must not carry records")
        if not self.ok and not self.error:
            raise ValueError("a failed FeedResult must say why (error)")


@dataclass(frozen=True)
class TrafficHistory:
    """The traffic snapshots a track is built from (oldest first, newest <= `at`).

    `origin_url` is the URL the newest snapshot was fetched from (replay: the recording's
    own marker, e.g. `archive:adsb.lol/...`); None when the source cannot tell (live).
    """

    snapshots: list[FeedResult]
    origin_url: str | None = None


class Source(Protocol):
    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        """Latest records for `feed` as of `at` (from the injected Clock)."""
        ...

    def disable(self, name: str) -> None:
        """Simulate a feed or station outage (demo step 5, safe-default tests)."""
        ...

    def enable(self, name: str) -> None: ...
