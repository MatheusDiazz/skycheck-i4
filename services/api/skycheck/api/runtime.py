"""Wiring for the worker role: Source + Clock + CycleStore, and the persisted outage switches.

Cloud Run keeps no state on disk and may run any instance for the next call, so the switch
set is loaded from the CycleStore at the start of every cycle and saved on every toggle.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

from pydantic import BaseModel, ValidationError

from skycheck.alerts import alternative_weather_change, compute_alerts
from skycheck.api.alternatives import AlternativeEvaluator
from skycheck.clock import Clock, ReplayClock, SystemClock
from skycheck.config import Settings
from skycheck.contracts import (
    Alert,
    CycleResult,
    FeedName,
    Flight,
    ReplayRequest,
    SegmentInfo,
    SwitchState,
)
from skycheck.cycle import assigned_stations, load_segments, run_cycle, unavailable_reader
from skycheck.ingest.source import Source
from skycheck.ingest.sources import ICAO_RE, LiveSource, ReplaySource, Switchable
from skycheck.llm.gemini import LLMProvider, LLMResult, get_provider
from skycheck.llm.pireps import Reader, make_reader
from skycheck.replay_control import apply_selection, load_selection
from skycheck.store.cycle_store import CycleStore, make_cycle_store
from skycheck.store.repo import FlightDecisionState, Repository

LOG = logging.getLogger(__name__)
FEEDS: tuple[str, ...] = get_args(FeedName)
MIN_LIVE_GAP_S = 60  # a live cycle less than this after the last one is skipped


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


def new_run_id() -> str:
    return f"R{uuid.uuid4().hex[:12]}"


def continued_run(store: CycleStore, active: Settings) -> str | None:
    """The run a (re)starting worker belongs to. It continues the stored result's run only when
    its clock continues too (live, or a replay of the same day resumed from the result). An
    explicit `SKYCHECK_REPLAY_START` restarts the clock at that moment, so it is a NEW run: a
    rehearsal's decisions are never inherited, however short the rehearsal was."""
    previous = previous_or_none(store)
    if previous is None or not previous.run_id or previous.source != active.skycheck_source:
        return None
    if active.skycheck_source == "live":
        return previous.run_id
    resumes = (
        previous.replay_date == active.skycheck_replay_date and not active.skycheck_replay_start
    )
    return previous.run_id if resumes else None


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
    # The run this worker is in (a replay start, a restart, a selection change, a clock rewind).
    # Stamped on every CycleResult; human decisions apply only within their run (ADR 0010).
    run_id: str | None = None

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
        run_id = continued_run(store, active)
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
            run_id=run_id,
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
        self.run_id = new_run_id()  # a chosen day/speed starts a new run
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
        if (
            source_kind == "live"
            and previous is not None
            and previous.source == "live"
            and 0 <= (self.wall_clock.now() - previous.written_at).total_seconds() < MIN_LIVE_GAP_S
        ):
            LOG.info("live cycle skipped: the last one is under %d s old", MIN_LIVE_GAP_S)
            return previous  # feed etiquette / OpenSky credits: one live pull per minute at most
        if self.run_id is None and previous is not None and previous.run_id:
            self.run_id = previous.run_id
        if previous is not None and self.clock.now() < previous.valid_at:
            self.run_id = None  # the clock went back: a new run, decisions do not carry over
        if self.run_id is None:
            self.run_id = new_run_id()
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
            demo_injection=(self.active or self.settings).skycheck_demo_injection,
        )
        LOG.info(
            "cycle %s llm_calls=%s", result.cycle_id, counter.calls if counter is not None else 0
        )
        result = result.model_copy(update={"run_id": self.run_id})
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
            flights = [d.flight for d in result.flights]
            tampered: list[str] = []
            states = repo.flight_states(flights, result.run_id or "", tampered)
            for decision_id in tampered:  # evidence broken: that flight counts as undecided
                LOG.error(
                    "decision %s failed its integrity check; alerts treat it as undecided",
                    decision_id,
                )
            held = {f: st.decision_id for f, st in states.items() if st.state == "held"}
            decided = {
                f: st.state for f, st in states.items() if st.alternative is None
            }  # approved ALTERNATIVES are judged by their own timings below
            alerts = compute_alerts(previous, result, held, decided)
            alerts.extend(self._alternative_alerts(previous, result, flights, states))
            created = repo.add_alerts(alerts)
            if created:
                LOG.info("alerts created: %s", [a.id for a in created])
        except Exception:
            LOG.exception("alert computation/persistence failed for cycle %s", result.cycle_id)

    def _alternative_alerts(
        self,
        previous: CycleResult | None,
        result: CycleResult,
        flights: list[Flight],
        states: dict[str, FlightDecisionState],
    ) -> list[Alert]:
        """weather_change for approved alternatives that are airborne by their own timings."""
        if previous is None:
            return []
        out: list[Alert] = []
        now_ev = AlternativeEvaluator(result, self.settings.data_dir)
        old_ev = AlternativeEvaluator(previous, self.settings.data_dir)
        for fl in flights:
            st = states.get(fl.id)
            if st is None or st.state != "approved" or st.alternative is None:
                continue
            cand = fl.model_copy(
                update={
                    "departure_at": st.alternative.departure_at,
                    "destination": st.alternative.destination,
                }
            )
            try:
                alt, after = now_ev.detail(cand)
                _, before = old_ev.detail(cand)
            except Exception:
                LOG.exception("approved alternative of %s not evaluated for alerts", fl.id)
                continue
            if not alt.timings or not (
                alt.departure_at <= result.valid_at <= alt.timings[-1].exit_at
            ):
                continue
            out.extend(
                alternative_weather_change(
                    fl.id, alt.timings, before, after, result.valid_at, result.cycle_id
                )
            )
        return out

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
