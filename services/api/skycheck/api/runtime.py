"""Wiring for the worker role: Source + Clock + CycleStore, and the persisted outage switches.

Cloud Run keeps no state on disk and may run any instance for the next call, so the switch
set is loaded from the CycleStore at the start of every cycle and saved on every toggle.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from pydantic import BaseModel, ValidationError

from skycheck.alerts import compute_alerts
from skycheck.clock import Clock, ReplayClock, SystemClock
from skycheck.config import Settings
from skycheck.contracts import CycleResult, FeedName, ReplayRequest, SegmentInfo, SwitchState
from skycheck.cycle import assigned_stations, load_segments, run_cycle, unavailable_reader
from skycheck.ingest.source import Source
from skycheck.ingest.sources import ICAO_RE, LiveSource, ReplaySource, Switchable
from skycheck.llm.gemini import LLMProvider, LLMResult, get_provider
from skycheck.llm.pireps import Reader, make_reader
from skycheck.replay_control import apply_selection, load_selection
from skycheck.store.cycle_store import CycleStore, make_cycle_store
from skycheck.store.repo import Repository

LOG = logging.getLogger(__name__)
FEEDS: tuple[str, ...] = get_args(FeedName)


def previous_or_none(store: CycleStore) -> CycleResult | None:
    """The worker's view of the last result. An unreadable one (e.g. written before a
    contract change) counts as *no previous result*: every feed then has no success
    time and is stale, so this fails safe instead of wedging the worker forever."""
    try:
        return store.latest()
    except (ValidationError, ValueError) as e:
        LOG.warning("previous CycleResult unreadable (%s); starting without it", type(e).__name__)
        return None


class CountingProvider:
    """Wraps a provider and counts model calls (cache hits never reach it): the cycle logs it."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.calls = 0

    def generate_structured[T: BaseModel](
        self, *, prompt: str, schema: type[T], model: str, prompt_version: str
    ) -> LLMResult[T]:
        self.calls += 1
        return self.inner.generate_structured(
            prompt=prompt, schema=schema, model=model, prompt_version=prompt_version
        )


def replay_roots(settings: Settings) -> list[Path]:
    """Where replay looks for `<date>/<feed>/…` recordings, in priority order.

    The demo-day pack (ADR 0003) and the test fixtures are committed; `data/recordings`
    holds the local recorder's (git-ignored) captures.
    """
    d = settings.data_dir
    return [
        d / "fixtures" / "demo-day" / "recordings",
        d / "fixtures" / "recordings",
        d / "recordings",
    ]


def recordings_dir(settings: Settings) -> Path:
    """The root that holds the configured replay date (default: the test fixtures)."""
    roots = replay_roots(settings)
    date = settings.skycheck_replay_date
    if date:
        for root in roots:
            if (root / date).is_dir():
                return root
    return roots[1]


def build_source(settings: Settings, clock: Clock) -> Source:
    if settings.skycheck_source == "live":
        return LiveSource.from_settings(settings, clock)
    return ReplaySource(recordings_dir(settings), data_dir=settings.data_dir)


def build_clock(
    settings: Settings,
    store: CycleStore | None = None,
    wall_clock: Clock | None = None,
) -> Clock:
    """Live: wall clock. Replay: a ReplayClock inside the recorded day (default: latest).

    Cloud Run instances start cold, so replay RESUMES from the stored result: it starts at
    `valid_at + speed * (wall_now - written_at)`, never earlier than `valid_at`, so replay
    time never goes backwards across instances.
    """
    if settings.skycheck_source == "live":
        return SystemClock()
    replay = ReplaySource(recordings_dir(settings), data_dir=settings.data_dir)
    if settings.skycheck_replay_start:
        # An explicit start always wins (rehearsals, demo resets).
        start = datetime.fromisoformat(settings.skycheck_replay_start).astimezone(UTC)
        return ReplayClock(start=start, speed=settings.skycheck_replay_speed)
    dates = replay.dates()
    date = settings.skycheck_replay_date or (dates[-1] if dates else None)
    first = replay.first_snapshot_time(date, ("metar", "traffic")) if date else None
    if first is None:
        LOG.warning("no replay recordings found; falling back to the wall clock")
        return SystemClock()
    start = first
    previous = previous_or_none(store) if store is not None else None
    # Resume only a replay of the same day; a live result or another day starts fresh.
    if previous is not None and previous.source == "replay" and previous.replay_date == date:
        wall = wall_clock or SystemClock()
        elapsed = max(0.0, (wall.now() - previous.written_at).total_seconds())
        resumed = previous.valid_at + timedelta(seconds=elapsed * settings.skycheck_replay_speed)
        start = max(start, resumed)
    return ReplayClock(start=start, speed=settings.skycheck_replay_speed)


@dataclass
class WorkerRuntime:
    settings: Settings
    source: Source
    clock: Clock
    store: CycleStore
    segments: list[SegmentInfo] = field(default_factory=list)
    wall_clock: Clock = field(default_factory=SystemClock)
    repo_factory: Callable[[], Repository] | None = None
    # What the worker actually runs with: `settings` overridden by the stored replay selection
    # (POST /api/replay, ADR 0010). `applied` is the selection the source/clock were built from.
    active: Settings | None = None
    applied: ReplayRequest | None = None
    # Test/ops hook: the provider the PIREP reader uses (default: get_provider(settings)).
    provider: LLMProvider | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        clock: Clock | None = None,
        source: Source | None = None,
        store: CycleStore | None = None,
        wall_clock: Clock | None = None,
        repo_factory: Callable[[], Repository] | None = None,
    ) -> WorkerRuntime:
        if repo_factory is None:
            repo_factory = lambda: Repository.from_settings(settings)  # noqa: E731
        store = store or make_cycle_store(settings)
        wall_clock = wall_clock or SystemClock()
        selection = load_selection(store)
        active = apply_selection(settings, selection)
        if selection is not None and selection.start_at is not None:
            # A cold instance resumes a replay of the same day instead of jumping back to start_at.
            previous = previous_or_none(store)
            if previous is not None and previous.replay_date == selection.date:
                active = active.model_copy(update={"skycheck_replay_start": None})
        clock = clock or build_clock(active, store, wall_clock)
        return cls(
            settings=settings,
            source=source or build_source(active, clock),
            clock=clock,
            store=store,
            segments=load_segments(settings.data_dir),
            wall_clock=wall_clock,
            repo_factory=repo_factory,
            active=active,
            applied=selection,
        )

    def _refresh_selection(self) -> None:
        """Pick up a replay day chosen through POST /api/replay since the last cycle. A chosen
        day restarts at its beginning (or `start_at`), never resumes the old clock."""
        selection = load_selection(self.store)
        if selection is None or selection == self.applied:
            return
        active = apply_selection(self.settings, selection)
        self.clock = build_clock(active, None, self.wall_clock)
        self.source = build_source(active, self.clock)
        self.active = active
        self.applied = selection
        LOG.info("replay selection applied: date=%s speed=%s", selection.date, selection.speed)

    def _sync_source(self, state: SwitchState) -> None:
        if isinstance(self.source, Switchable):
            self.source.apply_switches(state.feeds, state.stations)

    def known_stations(self) -> set[str]:
        return set(assigned_stations(self.segments))

    def run_once(self) -> CycleResult:
        self._refresh_selection()
        self._sync_source(self.store.load_switches())
        source_kind = (self.active or self.settings).skycheck_source
        replay_date = None
        if source_kind == "replay":
            replay_date = f"{self.clock.now():%Y-%m-%d}"
        previous = previous_or_none(self.store)
        counter, reader = self._pirep_reader()
        result = run_cycle(
            self.source,
            self.clock,
            self.segments,
            previous,
            source_kind=source_kind,
            replay_date=replay_date,
            data_dir=self.settings.data_dir,
            wall_clock=self.wall_clock,
            pirep_reader=reader,
        )
        LOG.info(
            "cycle %s llm_calls=%s", result.cycle_id, counter.calls if counter is not None else 0
        )
        self.store.put(result)
        self._publish_alerts(previous, result)
        return result

    def _pirep_reader(self) -> tuple[CountingProvider | None, Reader | None]:
        """The PIREP reader with the DB response cache (a second cycle at the same replay time
        makes no model call). Any setup failure -> None: the cycle then makes the pirep feed
        failed (red NO_DATA), never "no PIREPs"."""
        try:
            counter = CountingProvider(self.provider or get_provider(self.active or self.settings))
            cache = None
            if self.repo_factory is not None:
                cache = self.repo_factory().response_cache(self.clock.now)
            return counter, make_reader(counter, cache=cache)
        except Exception:
            LOG.exception("PIREP reader setup failed")
            return None, unavailable_reader

    def _publish_alerts(self, previous: CycleResult | None, result: CycleResult) -> None:
        """Alerts go to the DB. A DB outage must not stop the cycle (the colors are already
        published) but it is logged loudly: a lost alert is visible in the logs."""
        if self.repo_factory is None:
            return
        try:
            repo = self.repo_factory()
            created = repo.add_alerts(
                compute_alerts(previous, result, repo.held_flights(), repo.flight_states())
            )
            if created:
                LOG.info("alerts created: %s", [a.id for a in created])
        except Exception:
            LOG.exception("alert computation/persistence failed for cycle %s", result.cycle_id)

    def set_switch(self, name: str, *, disabled: bool) -> SwitchState:
        """Validate, persist, and apply a feed or station switch. Raises ValueError if unknown."""
        state = self.store.load_switches()
        feeds, stations = set(state.feeds), set(state.stations)
        key = name.strip()
        if key.lower() in FEEDS:
            (feeds.add if disabled else feeds.discard)(key.lower())
        elif ICAO_RE.match(key.upper()) and key.upper() in self.known_stations():
            (stations.add if disabled else stations.discard)(key.upper())
        else:
            raise ValueError(f"unknown feed or station: {name!r}")
        new = SwitchState(feeds=sorted(feeds), stations=sorted(stations))
        self.store.save_switches(new)
        self._sync_source(new)
        return new
