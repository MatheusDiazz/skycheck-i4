"""Where the worker publishes each CycleResult and the public API reads it.

Cloud Run services share no disk, so in the cloud this is a GCS object written by the
worker (objectUser) and read by the API (objectViewer only). Locally it is a file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from skycheck.contracts import CycleResult


class CycleStore(Protocol):
    def put(self, result: CycleResult) -> None: ...

    def latest(self) -> CycleResult | None:
        """The most recent result, or None if no cycle has run yet."""
        ...


class LocalCycleStore:
    def __init__(self, directory: Path) -> None:
        self._dir = directory

    @property
    def _latest(self) -> Path:
        return self._dir / "latest.json"

    def put(self, result: CycleResult) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._latest.with_suffix(".tmp")
        tmp.write_text(result.model_dump_json())
        tmp.replace(self._latest)  # atomic on POSIX

    def latest(self) -> CycleResult | None:
        if not self._latest.exists():
            return None
        return CycleResult.model_validate_json(self._latest.read_text())


class MemoryCycleStore:
    """For tests."""

    def __init__(self) -> None:
        self.items: list[CycleResult] = []

    def put(self, result: CycleResult) -> None:
        self.items.append(result)

    def latest(self) -> CycleResult | None:
        return self.items[-1] if self.items else None
