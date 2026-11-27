"""Settings from environment (.env locally, Secret Manager / Cloud Run env on GCP).

Every variable is documented in /.env.example. Keep the two in sync.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env", ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    # runtime
    skycheck_role: Literal["api", "worker"] = "api"
    skycheck_source: Literal["live", "replay"] = "replay"
    skycheck_replay_date: str | None = None
    # Demo step 6 only: add ONE staged (SIM, labelled) injection PIREP to the PIREP feed. ADR 0011.
    skycheck_demo_injection: bool = False
    skycheck_replay_start: str | None = None  # ISO UTC; default = first recording of the day
    skycheck_store: Literal["local", "gcs"] = "local"
    skycheck_local_scheduler: bool = False  # APScheduler every 5 min (local dev only)
    skycheck_replay_speed: float = Field(default=1.0, gt=0, le=10)
    # Private worker service URL: POST /api/replay pings its /internal/cycle so a new replay day
    # shows at once (best effort; without it the next scheduled cycle applies the selection).
    worker_url: str | None = None
    database_url: str = "sqlite:///./skycheck.db"
    # Cloud Run sets K_SERVICE. There the container disk is ephemeral and per instance, so a
    # SQLite DATABASE_URL would silently lose decisions (rule 7): refused unless explicitly allowed.
    k_service: str | None = None
    allow_ephemeral_db: bool = False
    feed_user_agent: str = "SkyCheck-I4-prototype"
    data_dir: Path = REPO_ROOT / "data"
    # Committed eval results behind GET /api/accuracy (the image copies evals/results to /app).
    evals_dir: Path = REPO_ROOT / "evals" / "results"
    # Weather model #1 artifact stem (`.../weather-v1`); None = models/artifacts/weather-v1.
    weather_model_path: Path | None = None
    # Trajectory model #3 artifact stem; None = models/artifacts/trajectory-v1.
    trajectory_model_path: Path | None = None

    # Gemini (hackathon requirement)
    llm_provider: Literal["gemini", "mock"] = "mock"
    gemini_api_key: SecretStr | None = None
    gemini_model_extract: str = "gemini-3.5-flash-lite"
    gemini_model_briefing: str = "gemini-4-hydrogen"

    # traffic
    opensky_client_id: str | None = None
    opensky_client_secret: SecretStr | None = None
    adsblol_api_key: SecretStr | None = None

    # Google Cloud
    gcp_project: str | None = None
    gcp_region: str = "us-east1"
    gcs_bucket: str | None = None
    cloudsql_instance: str | None = None

    @model_validator(mode="after")
    def _no_sqlite_on_cloud_run(self) -> Settings:
        if (
            self.k_service
            and not self.allow_ephemeral_db
            and make_url(self.database_url).get_backend_name() == "sqlite"
        ):
            raise ValueError(
                "DATABASE_URL is SQLite on Cloud Run (K_SERVICE is set): decisions would live "
                "on an ephemeral per-instance disk. Mount the database-url secret and deploy "
                "with --with-sql, or set ALLOW_EPHEMERAL_DB=1 for a throwaway demo."
            )
        return self

    @property
    def bucket(self) -> str | None:
        if self.gcs_bucket:
            return self.gcs_bucket
        return f"{self.gcp_project}-skycheck" if self.gcp_project else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
