"""Replay control (M9, ADR 0010): which recorded day the worker replays, and at what speed.

The selection is made through `POST /api/replay`, persisted in the CycleStore next to the outage
switches (Cloud Run keeps no state on disk), and applied by the worker at the start of its next
cycle. `apply_selection` turns the stored selection into the Settings the worker builds its
Source and Clock from; nothing here reads the wall clock (callers pass `wall_now`).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from skycheck.config import Settings
from skycheck.contracts import CycleResult, ReplayRequest, ReplayState
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import CycleStore

LOG = logging.getLogger(__name__)

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def available_dates(roots: list[Path]) -> list[str]:
    """Recorded days found under the replay roots: `<root>/<YYYY-MM-DD>/<feed>/...` (sorted)."""
    days: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if child.is_dir() and DATE_RE.fullmatch(child.name) and any(child.iterdir()):
                days.add(child.name)
    return sorted(days)


def live_configured(settings: Settings) -> bool:
    """Live feeds are available when the deployment runs live or has traffic credentials."""
    return settings.skycheck_source == "live" or bool(settings.opensky_client_id)


def validate(
    selection: ReplayRequest, settings: Settings, dates: list[str]
) -> tuple[int, str] | None:
    """(HTTP status, why) when `selection` cannot be applied, None when it can. The speed
    range (1..10x) is the contract's and is rejected with 422 before this runs."""
    if selection.date is None:
        return None if live_configured(settings) else (409, "live mode not configured")
    if not DATE_RE.fullmatch(selection.date):
        return 422, f"date must be YYYY-MM-DD, got {selection.date!r}"
    if selection.date not in dates:
        return 422, f"no recording for {selection.date} (available: {', '.join(dates) or 'none'})"
    if selection.start_at is not None:
        if selection.start_at.tzinfo is None:
            return 422, "start_at must be timezone-aware (UTC)"
        if f"{selection.start_at.astimezone(UTC):%Y-%m-%d}" != selection.date:
            return 422, "start_at must fall on the selected UTC day"
    return None


def apply_selection(settings: Settings, selection: ReplayRequest | None) -> Settings:
    """The Settings the worker runs with: the environment's, overridden by the selection."""
    if selection is None:
        return settings
    if selection.date is None:
        return settings.model_copy(update={"skycheck_source": "live"})
    start: datetime | None = selection.start_at
    return settings.model_copy(
        update={
            "skycheck_source": "replay",
            "skycheck_replay_date": selection.date,
            "skycheck_replay_speed": selection.speed,
            "skycheck_replay_start": start.astimezone(UTC).isoformat() if start else None,
        }
    )


def load_selection(store: CycleStore) -> ReplayRequest | None:
    """The stored replay selection; an unreadable one is ignored (the environment applies)."""
    try:
        return store.load_replay()
    except (ValidationError, ValueError) as e:
        LOG.warning("replay selection unreadable (%s); using the environment", type(e).__name__)
        return None


def _latest_or_none(store: CycleStore) -> CycleResult | None:
    try:
        return store.latest()
    except Exception:  # unreadable store: report the selection/environment instead
        LOG.warning("replay state: latest cycle unreadable")
        return None


def _day_start(roots: list[Path], settings: Settings, date: str) -> datetime | None:
    for root in roots:
        if (root / date).is_dir():
            try:
                return ReplaySource(root, data_dir=settings.data_dir).first_snapshot_time(
                    date, ("metar", "traffic")
                )
            except Exception:
                LOG.warning("replay state: cannot read the start of %s", date)
    return None


def current_state(
    settings: Settings, store: CycleStore, wall_now: datetime, roots: list[Path]
) -> ReplayState:
    """What the REPLAY badge shows. The stored selection wins (it is what the worker will run
    with); else the latest cycle; else the environment. `now` is the replay clock as of the
    latest cycle of that day, advanced at `speed` by the wall time since it was written; until
    the worker has run a cycle for a newly chosen day it is that day's start."""
    sel = load_selection(store)
    latest = _latest_or_none(store)
    mode: str
    date: str | None
    if sel is not None:
        mode = "live" if sel.date is None else "replay"
        date, speed = sel.date, (sel.speed if sel.date else 1.0)
    elif latest is not None:
        mode, date = latest.source, latest.replay_date
        speed = settings.skycheck_replay_speed if mode == "replay" else 1.0
    else:
        mode, date = settings.skycheck_source, settings.skycheck_replay_date
        speed = settings.skycheck_replay_speed if mode == "replay" else 1.0
    now = wall_now
    if mode == "replay" and date is not None:
        next_day = f"{datetime.fromisoformat(date) + timedelta(days=1):%Y-%m-%d}"
        if (
            latest is not None
            and latest.source == "replay"
            and latest.replay_date in (date, next_day)
        ):
            elapsed = max(0.0, (wall_now - latest.written_at).total_seconds())
            now = latest.valid_at + timedelta(seconds=elapsed * speed)
        else:  # chosen, not yet run by the worker
            start = sel.start_at if sel is not None and sel.start_at else None
            now = start or _day_start(roots, settings, date) or wall_now
    return ReplayState(
        mode="live" if mode == "live" else "replay",
        date=date,
        speed=speed,
        now=now,
        available_dates=available_dates(roots),
    )


def ping_worker(settings: Settings, post: Callable[..., Any] = httpx.post) -> bool:
    """Ask the private worker to run a cycle now so a new replay day shows at once. Best effort:
    False (and a log line) on any problem; the next scheduled cycle applies the selection anyway."""
    if not settings.worker_url:
        return False
    url = settings.worker_url.rstrip("/")
    headers: dict[str, str] = {}
    try:
        if settings.k_service:  # Cloud Run -> private worker: OIDC token, audience = worker URL
            from google.auth.transport.requests import Request
            from google.oauth2 import id_token

            token = id_token.fetch_id_token(Request(), url)  # type: ignore[no-untyped-call]
            headers["Authorization"] = f"Bearer {token}"
        res = post(f"{url}/internal/cycle", headers=headers, timeout=25.0)
        res.raise_for_status()
        return True
    except Exception as exc:
        LOG.warning("could not trigger a worker cycle (%s)", type(exc).__name__)
        return False
