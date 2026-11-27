"""SQLAlchemy 2 models and engine factory (SQLite locally, Cloud SQL Postgres in the cloud).

Cloud Run keeps nothing on disk, so everything the API and worker share beyond the CycleResult
(decisions, the snapshots they were made on, alerts, flight states, the briefing cache) lives
here. The `decisions` table is append-only (safety rule 7): updates and deletes through the ORM
raise, and the repository exposes no way to do either.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import StaticPool

from skycheck.config import Settings

LOG = logging.getLogger(__name__)


class UTCDateTime(sa.types.TypeDecorator[datetime]):
    """Timezone-aware UTC datetimes on every backend (SQLite drops the offset)."""

    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime: all times are UTC-aware")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class DecisionRow(Base):
    """Append-only: who, when, what, why, and the full snapshot with its SHA-256."""

    __tablename__ = "decisions"

    id: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    flight_id: Mapped[str] = mapped_column(sa.String(40), index=True)
    action: Mapped[str] = mapped_column(sa.String(20))
    reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    hold_reason_code: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    user: Mapped[str] = mapped_column(sa.String(120))
    role: Mapped[str] = mapped_column(sa.String(20))
    confirmed_by: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    confirmed_by_role: Mapped[str | None] = mapped_column(sa.String(20), nullable=True)
    alternative: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    snapshot: Mapped[dict[str, Any]] = mapped_column(sa.JSON)
    snapshot_sha256: Mapped[str] = mapped_column(sa.String(64))


class ServedSnapshotRow(Base):
    """Every snapshot the API showed (keyed by its hash), so a decision can name what was seen."""

    __tablename__ = "served_snapshots"

    sha256: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    flight_id: Mapped[str] = mapped_column(sa.String(40), index=True)
    cycle_id: Mapped[str] = mapped_column(sa.String(40))
    snapshot: Mapped[dict[str, Any]] = mapped_column(sa.JSON)
    # DATA time (replay-aware) at which it was served; rows older than 24 h are pruned.
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    # The flight's latest decision id when this snapshot was last served ("" = none yet). A
    # decision made on it is refused if the flight was decided since (`decided_since`). Wall and
    # data clocks differ in replay, so this is an id compare, not a timestamp compare.
    seen_decision_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)


class AlertRow(Base):
    __tablename__ = "alerts"

    id: Mapped[str] = mapped_column(sa.String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(sa.String(20))
    flight_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True, index=True)
    segment_id: Mapped[str | None] = mapped_column(sa.String(20), nullable=True)
    message: Mapped[str] = mapped_column(sa.Text)
    fact_ids: Mapped[list[str]] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    seen_by: Mapped[str | None] = mapped_column(sa.String(120), nullable=True)
    seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    sim: Mapped[bool] = mapped_column(sa.Boolean)


class BriefingCacheRow(Base):
    """Checker-passed LLM outputs, keyed by SHA-256(prompt version, model, fact list)."""

    __tablename__ = "briefing_cache"

    key: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    model: Mapped[str] = mapped_column(sa.String(80))
    prompt_version: Mapped[str] = mapped_column(sa.String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class FlightStateRow(Base):
    """Latest human decision per flight: approved or held.

    `flight_id` holds the STATE KEY `<sim day>:<flight id>:<HHMM departure>` (`repo.state_key`):
    SIM ids repeat every day, so a decision belongs to one scheduled flight, not to an id.
    `run_id` is the run (replay start, restart, rewind) the decision was made in: a decision
    applies only to the CURRENT run (ADR 0010), so a restarted rehearsal never inherits it.
    """

    __tablename__ = "flight_state"

    flight_id: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(sa.String(40), default="", server_default="")
    state: Mapped[str] = mapped_column(sa.String(20))
    decided_at: Mapped[datetime] = mapped_column(UTCDateTime)
    decision_id: Mapped[str] = mapped_column(sa.String(40))


@event.listens_for(DecisionRow, "before_update")
def _no_update(*_: object) -> None:
    raise RuntimeError("decisions are append-only (safety rule 7)")


@event.listens_for(DecisionRow, "before_delete")
def _no_delete(*_: object) -> None:
    raise RuntimeError("decisions are append-only (safety rule 7)")


def make_engine(settings: Settings, url: str | None = None) -> Engine:
    """SQLite (file or `:memory:`) or Postgres. With CLOUDSQL_INSTANCE set and a pg8000 URL, the
    cloud-sql-python-connector opens connections (`refresh_strategy="LAZY"`: no background
    refresh thread, which Cloud Run would throttle)."""
    raw = url or settings.database_url
    parsed = make_url(raw)
    if parsed.get_backend_name() == "sqlite":
        kwargs: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
        if parsed.database in (None, "", ":memory:"):
            kwargs["poolclass"] = StaticPool
        return sa.create_engine(parsed, **kwargs)
    if settings.cloudsql_instance and parsed.drivername == "postgresql+pg8000":
        from google.cloud.sql.connector import Connector

        connector = Connector(refresh_strategy="LAZY")
        instance = settings.cloudsql_instance

        def creator() -> Any:
            return connector.connect(
                instance,
                "pg8000",
                user=parsed.username,
                password=parsed.password,
                db=parsed.database,
            )

        return sa.create_engine("postgresql+pg8000://", creator=creator, pool_pre_ping=True)
    return sa.create_engine(parsed, pool_pre_ping=True)


POSTGRES_APPEND_ONLY_SQL = (
    """
    CREATE OR REPLACE FUNCTION decisions_append_only() RETURNS trigger AS $$
    BEGIN
      RAISE EXCEPTION 'decisions are append-only (safety rule 7)';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS decisions_no_update_delete ON decisions",
    """
    CREATE TRIGGER decisions_no_update_delete BEFORE UPDATE OR DELETE ON decisions
    FOR EACH ROW EXECUTE FUNCTION decisions_append_only()
    """,
    "DROP TRIGGER IF EXISTS decisions_no_truncate ON decisions",
    """
    CREATE TRIGGER decisions_no_truncate BEFORE TRUNCATE ON decisions
    FOR EACH STATEMENT EXECUTE FUNCTION decisions_append_only()
    """,
)
POSTGRES_APPEND_ONLY_DOWN = (
    "DROP TRIGGER IF EXISTS decisions_no_truncate ON decisions",
    "DROP TRIGGER IF EXISTS decisions_no_update_delete ON decisions",
    "DROP FUNCTION IF EXISTS decisions_append_only()",
)


def install_append_only(conn: sa.engine.Connection) -> bool:
    """Database-level append-only guard on `decisions` (PostgreSQL only; SQLite has the ORM
    guard above). Idempotent. Returns True if a trigger was installed."""
    if conn.dialect.name != "postgresql":
        return False
    for stmt in POSTGRES_APPEND_ONLY_SQL:
        conn.exec_driver_sql(stmt)
    return True


class SchemaOutOfDate(RuntimeError):
    """The database predates the models (a column is missing): run `alembic upgrade head`."""


def _require_current_columns(engine: Engine) -> None:
    """`create_all` never alters an existing table. A database at an older revision would fail
    later in odd places (or, worse, silently skip a safety check), so refuse to start."""
    insp = sa.inspect(engine)
    for name, table in Base.metadata.tables.items():
        have = {c["name"] for c in insp.get_columns(name)}
        missing = sorted({c.name for c in table.columns} - have)
        if missing:
            raise SchemaOutOfDate(
                f"table {name!r} is missing {missing}: the database is behind the code. "
                "Run `uv run alembic upgrade head` (infra/deploy.sh does this before deploying)."
            )


def ensure_schema(engine: Engine) -> None:
    """Create missing tables. Alembic (`alembic upgrade head`) is the managed path and a test
    keeps both identical; this makes a fresh SQLite file or empty database usable at start.
    On PostgreSQL it also (re)installs the append-only trigger on `decisions`."""
    Base.metadata.create_all(engine)
    _require_current_columns(engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            install_append_only(conn)
