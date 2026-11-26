"""Polite HTTP: one place for User-Agent, timeouts, rate limits and 429 backoff (AGENTS.md §11)."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timedelta

import httpx

from skycheck.clock import Clock
from skycheck.contracts import FeedName
from skycheck.ingest.raw import RawFetch, failed

LOG = logging.getLogger(__name__)

DEFAULT_RETRY_AFTER_S = 60.0
TIMEOUT_S = 20.0


class RateLimiter:
    """Sliding-window limiter driven by the injected Clock (no wall clock, no sleeping)."""

    def __init__(self, max_calls: int, per_seconds: float, clock: Clock) -> None:
        self.max_calls = max_calls
        self.per = timedelta(seconds=per_seconds)
        self._clock = clock
        self._calls: deque[datetime] = deque()

    def try_acquire(self) -> bool:
        now = self._clock.now()
        while self._calls and now - self._calls[0] >= self.per:
            self._calls.popleft()
        if len(self._calls) >= self.max_calls:
            return False
        self._calls.append(now)
        return True


def retry_after_seconds(headers: Mapping[str, str]) -> float:
    """Seconds to back off, from Retry-After (or OpenSky's X-Rate-Limit-Retry-After-Seconds)."""
    for name in ("retry-after", "x-rate-limit-retry-after-seconds"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            return max(0.0, float(value))
        except ValueError:
            continue
    return DEFAULT_RETRY_AFTER_S


class HttpFetcher:
    """GET with a 429 gate: after a 429 no request is sent until Retry-After has passed."""

    def __init__(
        self,
        client: httpx.Client,
        clock: Clock,
        limiter: RateLimiter | None = None,
        name: str = "http",
    ) -> None:
        self.client = client
        self.clock = clock
        self.limiter = limiter
        self.name = name
        self.blocked_until: datetime | None = None
        self.last_headers: Mapping[str, str] = {}

    def get(
        self,
        feed: FeedName,
        url: str,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RawFetch:
        now = self.clock.now()
        full_url = str(httpx.URL(url, params=dict(params) if params else None))
        if self.blocked_until is not None and now < self.blocked_until:
            wait = (self.blocked_until - now).total_seconds()
            return failed(
                feed, full_url, now, f"{self.name}: backing off after 429 ({wait:.0f}s left)"
            )
        if self.limiter is not None and not self.limiter.try_acquire():
            return failed(
                feed, full_url, now, f"{self.name}: local rate limit reached, not calling"
            )
        try:
            r = self.client.get(url, params=dict(params) if params else None, headers=headers)
        except httpx.HTTPError as exc:
            return failed(feed, full_url, now, f"{self.name}: {type(exc).__name__}: {exc}")
        self.last_headers = dict(r.headers)
        if r.status_code == 429:
            wait = retry_after_seconds(r.headers)
            self.blocked_until = now + timedelta(seconds=wait)
            LOG.warning("%s: HTTP 429, backing off %.0fs", self.name, wait)
            return failed(
                feed, full_url, now, f"{self.name}: HTTP 429, retry after {wait:.0f}s", 429
            )
        if r.status_code != 200:
            return failed(feed, full_url, now, f"{self.name}: HTTP {r.status_code}", r.status_code)
        return RawFetch(
            feed=feed,
            url=full_url,
            fetched_at=now,
            ok=True,
            http_status=200,
            payload=r.text,
            content_type=r.headers.get("content-type"),
        )
