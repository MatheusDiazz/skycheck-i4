"""FastAPI app factory. SKYCHECK_ROLE picks the routers (AGENTS.md §10):

- api    -> public /api/* (served behind Firebase Hosting's /api/** rewrite)
- worker -> private /internal/* (Cloud Scheduler with OIDC; never public)
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

from skycheck.clock import Clock, SystemClock
from skycheck.config import Settings, get_settings
from skycheck.contracts import Health

PROTOTYPE_NOTICE = "Prototype. Not for real flight decisions. Air taxi flights are simulated (SIM)."


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or get_settings()
    clock = clock or SystemClock()
    app = FastAPI(title="SkyCheck I-4", version="0.1.0", description=PROTOTYPE_NOTICE)

    def health() -> Health:
        return Health(
            status="ok",
            role=settings.skycheck_role,
            source=settings.skycheck_source,
            now=clock.now(),
            prototype_notice=PROTOTYPE_NOTICE,
        )

    if settings.skycheck_role == "api":
        public = APIRouter(prefix="/api", tags=["public"])
        public.add_api_route("/health", health, methods=["GET"], response_model=Health)
        app.include_router(public)
    else:
        internal = APIRouter(prefix="/internal", tags=["internal"])
        internal.add_api_route("/health", health, methods=["GET"], response_model=Health)
        app.include_router(internal)

    return app


app = create_app()
