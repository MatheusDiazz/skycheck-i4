"""FastAPI app factory. SKYCHECK_ROLE picks the routers (AGENTS.md §10):

- api    -> public /api/* (served behind Firebase Hosting's /api/** rewrite); read-only
- worker -> private /internal/* (Cloud Scheduler with OIDC; never public); runs the cycle
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from skycheck.accuracy import load_report
from skycheck.api.decisions import BriefingWriter, DecisionService, _make_briefing
from skycheck.api.roster import DEMO_ROSTER, Roster
from skycheck.api.runtime import replay_roots
from skycheck.clock import Clock, SystemClock
from skycheck.config import Settings, get_settings
from skycheck.contracts import (
    AccuracyReport,
    Alert,
    AlternativesResponse,
    Answer,
    BriefingView,
    CycleResult,
    CycleSummary,
    Decision,
    DecisionRequest,
    FeedName,
    FeedStatus,
    FlightDetail,
    Health,
    QuestionRequest,
    RawRecordOut,
    ReplayRequest,
    ReplayState,
    RosterUser,
    SeenRequest,
    SwitchState,
)
from skycheck.cycle import reage, reage_result, select_horizon, summarize
from skycheck.ingest.source import Source
from skycheck.llm.gemini import LLMProvider, get_provider
from skycheck.replay_control import (
    available_dates,
    current_state,
    load_selection,
    ping_worker,
    validate,
)
from skycheck.store.cycle_store import CycleStore, make_cycle_store
from skycheck.store.repo import Repository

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
    repo: Repository | None = None,
    provider: LLMProvider | None = None,
    briefing_writer: BriefingWriter = _make_briefing,
    roster: Roster | None = None,
    worker_ping: Callable[[], bool] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    worker = settings.skycheck_role == "worker"
    runtime = None
    repo_holder: list[Repository] = [repo] if repo is not None else []

    def get_repo() -> Repository:
        """The shared DB, opened on first use (so offline tests and the worker boot cheaply)."""
        if not repo_holder:
            repo_holder.append(Repository.from_settings(settings))
        return repo_holder[0]

    if worker:
        from skycheck.api.runtime import WorkerRuntime

        runtime = WorkerRuntime.from_settings(
            settings, clock, source, store, wall_clock, repo_factory=get_repo
        )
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

    @app.exception_handler(SQLAlchemyError)
    async def db_error(_: Request, exc: SQLAlchemyError) -> JSONResponse:
        LOG.error("database error: %s", type(exc).__name__)  # no SQL/params in logs
        return JSONResponse({"detail": "database unavailable"}, status_code=503)

    def health() -> Health:
        return Health(
            status="ok",
            role=settings.skycheck_role,
            source=settings.skycheck_source,
            now=(runtime.clock if runtime is not None else clock).now(),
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

        def corridor(at: str | None = None) -> CycleResult:
            """`at`: minutes 0..180 or an ISO time: the slider horizon (statuses replaced)."""
            # Re-aged against the wall clock: a dead worker turns every segment red NO_DATA
            # instead of freezing the last colors on screen (ADR 0002). Horizons are re-aged too.
            aged = reage_result(latest_or_503(), clock.now())
            try:
                return select_horizon(aged, at)
            except ValueError as exc:
                raise HTTPException(422, detail=str(exc)) from exc
            except LookupError as exc:
                raise HTTPException(503, detail=str(exc)) from exc

        service = DecisionService(
            repo_factory=get_repo,
            latest=latest_or_503,
            clock=clock,
            roster=roster or Roster(),
            provider_factory=lambda: provider or get_provider(settings),
            briefing_writer=briefing_writer,
            data_dir=settings.data_dir,
        )

        def flights() -> list[FlightDetail]:
            """The SIM day's flights in departure order, re-aged, with decisions overlaid."""
            return service.flights()[1]

        def flight(flight_id: str) -> FlightDetail:
            for d in service.flights()[1]:
                if d.flight.id == flight_id:
                    return d
            raise HTTPException(404, detail=f"unknown flight {flight_id!r}")

        def briefing(flight_id: str) -> BriefingView:
            return service.briefing_view(flight_id)

        def question(flight_id: str, body: QuestionRequest) -> Answer:
            return service.question(flight_id, body)

        def decide(flight_id: str, body: DecisionRequest) -> Decision:
            return service.decide(flight_id, body)

        def decisions() -> list[Decision]:
            return service.decisions()

        def alerts() -> list[Alert]:
            return service.alerts()

        def alert_seen(alert_id: str, body: SeenRequest) -> Alert:
            return service.mark_seen(alert_id, body)

        def roster_list() -> list[RosterUser]:
            return list((roster or Roster(DEMO_ROSTER)).users)

        def raw_record(ref: str) -> RawRecordOut:
            """The original record behind a fact (evidence), from the latest cycle."""
            for rec in latest_or_503().raw:
                if rec.ref == ref:
                    return rec
            raise HTTPException(404, detail=f"unknown raw record {ref!r}")

        def freshness() -> list[FeedStatus]:
            # Wall time, not the replay clock: age = (valid_at - t) + (wall_now - written_at).
            return reage(latest_or_503(), clock.now())

        def alternatives(flight_id: str) -> AlternativesResponse:
            """Proposals only (rule 6): no decision is written, no flight changes."""
            return service.alternatives(flight_id)

        def report_pdf(flight_id: str, decision_id: str) -> Response:
            pdf = service.report_pdf(flight_id, decision_id)
            return Response(
                pdf,
                media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{decision_id}.pdf"'},
            )

        def accuracy() -> AccuracyReport:
            return load_report(settings.evals_dir)

        roots = replay_roots(settings)

        def replay_get() -> ReplayState:
            return current_state(settings, store, clock.now(), roots)

        def replay_set(body: ReplayRequest) -> ReplayState:
            """Choose the replay day/speed (or live). Stored for the worker, which applies it at
            the start of its next cycle (pinged now when WORKER_URL is set). ADR 0010."""
            problem = validate(body, settings, available_dates(roots))
            if problem is not None:
                raise HTTPException(problem[0], detail=problem[1])
            changed = load_selection(store) != body
            try:
                store.save_replay(body)
            except Exception as exc:  # not stored = not selected: never claim success
                LOG.exception("replay selection not stored")
                raise HTTPException(503, detail="replay selection could not be stored") from exc
            if (
                changed
            ):  # an unchanged selection must not trigger another (live: credit-costing) cycle
                (worker_ping or (lambda: ping_worker(settings)))()
            return current_state(settings, store, clock.now(), roots)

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

        public.add_api_route("/corridor", corridor, methods=["GET"], response_model=CycleResult)
        public.add_api_route(
            "/flights", flights, methods=["GET"], response_model=list[FlightDetail]
        )
        public.add_api_route(
            "/flights/{flight_id}", flight, methods=["GET"], response_model=FlightDetail
        )
        public.add_api_route(
            "/flights/{flight_id}/briefing", briefing, methods=["GET"], response_model=BriefingView
        )
        public.add_api_route(
            "/flights/{flight_id}/question", question, methods=["POST"], response_model=Answer
        )
        public.add_api_route(
            "/flights/{flight_id}/decisions", decide, methods=["POST"], response_model=Decision
        )
        public.add_api_route(
            "/flights/{flight_id}/alternatives",
            alternatives,
            methods=["POST"],
            response_model=AlternativesResponse,
        )
        public.add_api_route(
            "/flights/{flight_id}/report.pdf",
            report_pdf,
            methods=["GET"],
            response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}},
        )
        public.add_api_route("/accuracy", accuracy, methods=["GET"], response_model=AccuracyReport)
        public.add_api_route("/replay", replay_get, methods=["GET"], response_model=ReplayState)
        public.add_api_route("/replay", replay_set, methods=["POST"], response_model=ReplayState)
        public.add_api_route(
            "/decisions", decisions, methods=["GET"], response_model=list[Decision]
        )
        public.add_api_route("/alerts", alerts, methods=["GET"], response_model=list[Alert])
        public.add_api_route(
            "/alerts/{alert_id}/seen", alert_seen, methods=["POST"], response_model=Alert
        )
        public.add_api_route(
            "/roster", roster_list, methods=["GET"], response_model=list[RosterUser]
        )
        public.add_api_route(
            "/raw/{ref:path}", raw_record, methods=["GET"], response_model=RawRecordOut
        )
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
