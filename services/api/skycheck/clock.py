"""The only module allowed to read the wall clock (AGENTS.md §6).

Everything else receives a `Clock`. Replay mode uses `ReplayClock`, which maps
real elapsed time onto a recorded day at up to 10x speed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

MAX_REPLAY_SPEED = 10.0


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware UTC."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def _monotonic() -> float:
    return time.monotonic()


@dataclass
class ReplayClock:
    """Starts at `start` (a recorded moment) and advances `speed` x real time."""

    start: datetime
    speed: float = 1.0
    _t0: float = field(default_factory=_monotonic, repr=False)

    def __post_init__(self) -> None:
        if self.start.tzinfo is None:
            raise ValueError("ReplayClock.start must be timezone-aware (UTC)")
        if not 0 < self.speed <= MAX_REPLAY_SPEED:
            raise ValueError(f"replay speed must be in (0, {MAX_REPLAY_SPEED}]")

    def now(self) -> datetime:
        elapsed = (_monotonic() - self._t0) * self.speed
        return self.start.astimezone(UTC) + timedelta(seconds=elapsed)


@dataclass
class FixedClock:
    """For tests: time stands still unless advanced explicitly."""

    t: datetime

    def now(self) -> datetime:
        return self.t

    def advance(self, **kwargs: float) -> None:
        self.t = self.t + timedelta(**kwargs)
