"""The raw outcome of one HTTP fetch, exactly what the recorder stores and replay re-parses.

Live fetch and replay both go: `RawFetch` -> `parse.parse_raw` -> `FeedResult`. One parser
path means a replayed day behaves exactly like live data (including failures).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from skycheck.contracts import FeedName


@dataclass(frozen=True)
class RawFetch:
    feed: FeedName
    url: str
    fetched_at: datetime
    ok: bool
    http_status: int | None = None
    error: str | None = None
    payload: str | None = None  # response body, byte-for-byte as text
    content_type: str | None = None

    def __post_init__(self) -> None:
        if self.ok and self.payload is None:
            raise ValueError("an ok RawFetch must carry a payload")
        if not self.ok and not self.error:
            raise ValueError("a failed RawFetch must say why (error)")

    def to_json(self) -> dict[str, Any]:
        return {
            "feed": self.feed,
            "url": self.url,
            "fetched_at": self.fetched_at.astimezone(UTC).isoformat(),
            "ok": self.ok,
            "http_status": self.http_status,
            "error": self.error,
            "content_type": self.content_type,
            "payload": self.payload,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> RawFetch:
        return cls(
            feed=d["feed"],
            url=d.get("url", ""),
            fetched_at=parse_utc(d["fetched_at"]),
            ok=bool(d["ok"]),
            http_status=d.get("http_status"),
            error=d.get("error"),
            payload=d.get("payload"),
            content_type=d.get("content_type"),
        )


def failed(
    feed: FeedName, url: str, at: datetime, error: str, status: int | None = None
) -> RawFetch:
    return RawFetch(feed=feed, url=url, fetched_at=at, ok=False, http_status=status, error=error)


def parse_utc(value: str) -> datetime:
    """ISO-8601 (with Z or offset) -> aware UTC. Naive input is rejected."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value!r}")
    return dt.astimezone(UTC)
