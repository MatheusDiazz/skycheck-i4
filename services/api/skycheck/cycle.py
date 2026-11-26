"""The 5-minute cycle (AGENTS.md §10). M1 scope: collect + freshness + latest obs.

Implemented by the data lane. Signature is the contract the worker route relies on.
"""

from __future__ import annotations

from skycheck.clock import Clock
from skycheck.contracts import CycleResult
from skycheck.ingest.source import Source


def run_cycle(source: Source, clock: Clock) -> CycleResult:  # pragma: no cover - M1 data lane
    raise NotImplementedError("run_cycle is implemented in M1 by the data lane")
