"""FastAPI app factory. SKYCHECK_ROLE picks the routers (AGENTS.md §10):

- api    -> public /api/* (served behind Firebase Hosting's /api/** rewrite); read-only
- worker -> private /internal/* (Cloud Scheduler with OIDC; never public); runs the cycle
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException

from skycheck.clock import Clock, SystemClock
from skycheck.config import Settings, get_settings
from skycheck.contracts import (
    CycleResult,
    CycleSummary,
    FeedName,
    FeedStatus,
    Flight,
    Health,
    RawEvidence,
    SwitchState,
)
from skycheck.core.flight_status import rederive
from skycheck.core.freshness import serve_statuses
from skycheck.cycle import load_segments, reage, summarize
from skycheck.ingest.source import Source
from skycheck.store.cycle_store import CycleStore, make_cycle_store

LOG = logging.getLogger(__name__)

PROTOTYPE_NOTICE = "Prototype. Not for real flight decisions. Air taxi flights are simulated (SIM)."
CYCLE_INTERVAL_MIN = 5

# Public layer name -> committed GeoJSON in DATA_DIR/corridor. Names only, never paths.
LAYER_FILES = {
    "corridor": "segments.geojson",
    "entry_exit": "entry_exit.geojson",
    "airspace": "airspace.geojson",
    "troutes": "troutes.geojson",
}


def corridor_layer(segments: dict[str, Any], waypoints: dict[str, Any]) -> dict[str, Any]:
    """One FeatureCollection: segment LineStrings (`properties.id`) + waypoint Points (`ident`)."""
    points = [
        {
            "type": "Feature",
            "properties": {
                "ident": w["ident"],
                "name": w.get("name"),
                "vertiport": bool(w.get("vertiport", False)),
                "approx": bool(w.get("approx", False)),
                "stations": w.get("stations", []),
            },
            "geometry": {"type": "Point", "coordinates": [w["lon"], w["lat"]]},
        }
        for w in waypoints["waypoints"]
    ]
    return {"type": "FeatureCollection", "features": [*segments["features"], *points]}


def create_app(
    settings: Settings | None = None,
    clock: Clock | None = None,
    store: CycleStore | None = None,
    source: Source | None = None,
    wall_clock: Clock | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    worker = settings.skycheck_role == "worker"
    runtime = None
    if worker:
        from skycheck.api.runtime import WorkerRuntime

        runtime = WorkerRuntime.from_settings(settings, clock, source, store, wall_clock)
        store = runtime.store
        clock = runtime.clock
    else:
        store = store or make_cycle_store(settings)
        clock = clock or SystemClock()  # the API's clock is always wall time

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        scheduler = None
        if worker and settings.skycheck_local_scheduler and runtime is not None:
            from apscheduler.schedulers.background import BackgroundScheduler

            scheduler = BackgroundScheduler()
            scheduler.add_job(runtime.run_once, "interval", minutes=CYCLE_INTERVAL_MIN)
            scheduler.start()
            LOG.info("local scheduler: a cycle every %d min", CYCLE_INTERVAL_MIN)
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    app = FastAPI(
        title="SkyCheck I-4", version="0.1.0", description=PROTOTYPE_NOTICE, lifespan=lifespan
    )

    def health() -> Health:
        return Health(
            status="ok",
            role=settings.skycheck_role,
            source=settings.skycheck_source,
            now=clock.now(),
            prototype_notice=PROTOTYPE_NOTICE,
        )

    if not worker:
        public = APIRouter(prefix="/api", tags=["public"])
        public.add_api_route("/health", health, methods=["GET"], response_model=Health)

        def latest_or_503() -> CycleResult:
            try:
                result = store.latest()
            except Exception as exc:  # unreadable store = no data, never an empty 200
                LOG.exception("cycle store read failed")
                raise HTTPException(503, detail="cycle store unavailable") from exc
            if result is None:
                raise HTTPException(503, detail="no cycle has run yet")
            return result

        def corridor() -> CycleResult:
            # Re-age with wall time (like /freshness): a dead worker must turn every
            # segment red NO_DATA, never freeze its last colors on screen (rule 2).
            result = latest_or_503()
            wall_now = clock.now()
            try:
                since_written = max(timedelta(0), wall_now - result.written_at)
                # The committed corridor, not the stored list: a segment missing from a
                # bad or old stored result is served red, never silently dropped.
                segments = load_segments(settings.data_dir)
                statuses = serve_statuses(
                    segments,
                    result.statuses,
                    reage(result, wall_now),
                    stations=result.stations,
                    data_now=result.valid_at + since_written,
                    valid_at=result.valid_at,
                    source=result.source,
                )
            except Exception as exc:  # never fall back to the stored colors (rule 2)
                LOG.exception("serving statuses failed")
                raise HTTPException(503, detail="segment statuses unavailable") from exc
            # Flights are re-colored against the SERVED statuses and the data time now, so a
            # dead worker turns them red too; a stored green is never trusted (rule 2).
            data_now = result.valid_at + since_written
            served = [rederive(f, statuses, data_now) for f in result.flights]
            return result.model_copy(
                update={"segments": segments, "statuses": statuses, "flights": served}
            )

        def served_flights() -> list[Flight]:
            result = corridor()
            if not result.flights:  # never an empty 200: no flights means a failure
                raise HTTPException(503, detail=result.flights_error or "no flights in the cycle")
            return result.flights

        def flights() -> list[Flight]:
            return sorted(served_flights(), key=lambda f: (f.departure_at, f.id))

        def flight(flight_id: str) -> Flight:
            for f in served_flights():
                if f.id == flight_id:
                    return f
            raise HTTPException(404, detail=f"unknown flight {flight_id!r}")

        def freshness() -> list[FeedStatus]:
            # Wall time, not the replay clock: age = (valid_at - t) + (wall_now - written_at).
            return reage(latest_or_503(), clock.now())

        layer_cache: dict[str, dict[str, Any]] = {}

        def layer(name: str) -> dict[str, Any]:
            filename = LAYER_FILES.get(name)
            if filename is None:
                raise HTTPException(404, detail=f"unknown layer {name!r}")
            if name not in layer_cache:
                folder = settings.data_dir / "corridor"
                try:
                    doc = json.loads((folder / filename).read_text())
                    if name == "corridor":  # segments (id) + airport/vertiport points (ident)
                        wp = json.loads((folder / "waypoints.json").read_text())
                        doc = corridor_layer(doc, wp)
                    layer_cache[name] = doc
                except OSError as exc:
                    raise HTTPException(404, detail=f"layer {name!r} not available") from exc
            return layer_cache[name]

        def raw(ref: str) -> RawEvidence:
            """An original record from the latest cycle (Segment detail, briefing tags)."""
            for rec in latest_or_503().raw_records:
                if rec.ref == ref:
                    return rec
            raise HTTPException(404, detail="raw record not in the latest cycle")

        public.add_api_route("/corridor", corridor, methods=["GET"], response_model=CycleResult)
        public.add_api_route("/flights", flights, methods=["GET"], response_model=list[Flight])
        public.add_api_route("/flights/{flight_id}", flight, methods=["GET"], response_model=Flight)
        public.add_api_route("/raw/{ref}", raw, methods=["GET"], response_model=RawEvidence)
        public.add_api_route(
            "/freshness", freshness, methods=["GET"], response_model=list[FeedStatus]
        )
        public.add_api_route(
            "/layers/{name}", layer, methods=["GET"], response_model=dict[str, Any]
        )
        app.include_router(public)
    else:
        assert runtime is not None
        internal = APIRouter(prefix="/internal", tags=["internal"])
        internal.add_api_route("/health", health, methods=["GET"], response_model=Health)

        def run_cycle_now() -> CycleSummary:
            return summarize(runtime.run_once())

        def toggle(name: str, disabled: bool) -> SwitchState:
            try:
                return runtime.set_switch(name, disabled=disabled)
            except ValueError as exc:
                raise HTTPException(404, detail=str(exc)) from exc

        def feed_disable(name: FeedName) -> SwitchState:
            return toggle(name, True)

        def feed_enable(name: FeedName) -> SwitchState:
            return toggle(name, False)

        def station_disable(icao: str) -> SwitchState:
            return toggle(icao, True)

        def station_enable(icao: str) -> SwitchState:
            return toggle(icao, False)

        for path, fn in (
            ("/feeds/{name}/disable", feed_disable),
            ("/feeds/{name}/enable", feed_enable),
            ("/stations/{icao}/disable", station_disable),
            ("/stations/{icao}/enable", station_enable),
        ):
            internal.add_api_route(path, fn, methods=["POST"], response_model=SwitchState)
        internal.add_api_route(
            "/cycle", run_cycle_now, methods=["POST"], response_model=CycleSummary
        )
        app.include_router(internal)

    return app


app = create_app()
