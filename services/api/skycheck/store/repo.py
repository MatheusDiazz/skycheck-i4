"""Repository functions over the SQLAlchemy models. Sessions are per call (stateless)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from skycheck.config import Settings
from skycheck.contracts import (
    Alert,
    AlternativeChoice,
    Decision,
    DecisionRequest,
    DecisionSnapshot,
)
from skycheck.hashing import sha256_of
from skycheck.llm.gemini import CacheEntry
from skycheck.store.db import (
    AlertRow,
    BriefingCacheRow,
    DecisionRow,
    FlightStateRow,
    ServedSnapshotRow,
    ensure_schema,
    make_engine,
)

LOG = logging.getLogger(__name__)


class SnapshotMismatch(Exception):
    """A stored snapshot no longer hashes to its key: the evidence was altered."""


class Repository:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        ensure_schema(engine)

    @classmethod
    def from_settings(cls, settings: Settings) -> Repository:
        return cls(make_engine(settings))

    def session(self) -> Session:
        return self._sessions()

    # ------------------------------------------------------------ served snapshots
    def put_snapshot(self, sha256: str, snapshot: DecisionSnapshot, created_at: datetime) -> None:
        with self.session() as s, s.begin():
            if s.get(ServedSnapshotRow, sha256) is not None:
                return
            s.add(
                ServedSnapshotRow(
                    sha256=sha256,
                    flight_id=snapshot.flight.id,
                    cycle_id=snapshot.cycle_id,
                    snapshot=snapshot.model_dump(mode="json"),
                    created_at=created_at,
                )
            )

    def get_snapshot(self, sha256: str, flight_id: str) -> DecisionSnapshot | None:
        """The snapshot served for `flight_id` with this hash, re-hashed on the way out."""
        with self.session() as s:
            row = s.get(ServedSnapshotRow, sha256)
            if row is None or row.flight_id != flight_id:
                return None
            snap = DecisionSnapshot.model_validate(row.snapshot)
        if sha256_of(snap) != sha256:
            raise SnapshotMismatch(sha256)
        return snap

    # ------------------------------------------------------------ decisions (append-only)
    def add_decision(self, decision: Decision, state: str) -> None:
        """Insert the decision and update the flight's state in ONE transaction."""
        req = decision.request
        with self.session() as s, s.begin():
            s.add(
                DecisionRow(
                    id=decision.id,
                    flight_id=decision.flight_id,
                    action=req.action,
                    reason=req.reason,
                    hold_reason_code=req.hold_reason_code,
                    user=req.user,
                    role=req.role,
                    confirmed_by=req.confirmed_by,
                    confirmed_by_role=req.confirmed_by_role,
                    alternative=req.alternative.model_dump(mode="json")
                    if req.alternative
                    else None,
                    created_at=decision.created_at,
                    snapshot=decision.snapshot.model_dump(mode="json"),
                    snapshot_sha256=decision.snapshot_sha256,
                )
            )
            row = s.get(FlightStateRow, decision.flight_id)
            if row is None:
                s.add(
                    FlightStateRow(
                        flight_id=decision.flight_id,
                        state=state,
                        decided_at=decision.created_at,
                        decision_id=decision.id,
                    )
                )
            else:
                row.state = state
                row.decided_at = decision.created_at
                row.decision_id = decision.id

    @staticmethod
    def _decision(row: DecisionRow) -> Decision:
        snap = DecisionSnapshot.model_validate(row.snapshot)
        if sha256_of(snap) != row.snapshot_sha256:
            raise SnapshotMismatch(row.id)
        return Decision(
            id=row.id,
            flight_id=row.flight_id,
            request=DecisionRequest.model_validate(
                {
                    "action": row.action,
                    "reason": row.reason,
                    "hold_reason_code": row.hold_reason_code,
                    "user": row.user,
                    "role": row.role,
                    "confirmed_by": row.confirmed_by,
                    "confirmed_by_role": row.confirmed_by_role,
                    "alternative": AlternativeChoice.model_validate(row.alternative)
                    if row.alternative
                    else None,
                    "shown_snapshot_sha256": row.snapshot_sha256,
                }
            ),
            created_at=row.created_at,
            snapshot=snap,
            snapshot_sha256=row.snapshot_sha256,
        )

    def list_decisions(self, flight_id: str | None = None) -> list[Decision]:
        """Newest first."""
        q = sa.select(DecisionRow).order_by(DecisionRow.created_at.desc(), DecisionRow.id.desc())
        if flight_id:
            q = q.where(DecisionRow.flight_id == flight_id)
        with self.session() as s:
            return [self._decision(r) for r in s.scalars(q)]

    # ------------------------------------------------------------ flight state
    def flight_states(self) -> dict[str, str]:
        with self.session() as s:
            return {r.flight_id: r.state for r in s.scalars(sa.select(FlightStateRow))}

    def held_flights(self) -> dict[str, str]:
        """flight_id -> id of the decision that put it on hold."""
        with self.session() as s:
            q = sa.select(FlightStateRow).where(FlightStateRow.state == "held")
            return {r.flight_id: r.decision_id for r in s.scalars(q)}

    # ------------------------------------------------------------ alerts
    @staticmethod
    def _alert(row: AlertRow) -> Alert:
        return Alert.model_validate(
            {
                "id": row.id,
                "kind": row.kind,
                "flight_id": row.flight_id,
                "segment_id": row.segment_id,
                "message": row.message,
                "fact_ids": list(row.fact_ids),
                "created_at": row.created_at,
                "seen_by": row.seen_by,
                "seen_at": row.seen_at,
                "sim": row.sim,
            }
        )

    def add_alerts(self, alerts: Iterable[Alert]) -> list[Alert]:
        """Insert alerts that do not exist yet (ids are deterministic, so a re-run adds none).
        Returns the ones actually created."""
        created: list[Alert] = []
        for a in alerts:
            try:
                with self.session() as s, s.begin():
                    if s.get(AlertRow, a.id) is not None:
                        continue
                    s.add(
                        AlertRow(
                            id=a.id,
                            kind=a.kind,
                            flight_id=a.flight_id,
                            segment_id=a.segment_id,
                            message=a.message,
                            fact_ids=list(a.fact_ids),
                            created_at=a.created_at,
                            seen_by=a.seen_by,
                            seen_at=a.seen_at,
                            sim=a.sim,
                        )
                    )
                created.append(a)
            except IntegrityError:  # lost a race with another worker instance: fine
                continue
        return created

    def list_alerts(self) -> list[Alert]:
        """Unseen first, then newest first."""
        q = sa.select(AlertRow).order_by(
            (AlertRow.seen_at.is_not(None)).asc(), AlertRow.created_at.desc(), AlertRow.id
        )
        with self.session() as s:
            return [self._alert(r) for r in s.scalars(q)]

    def mark_seen(self, alert_id: str, user: str, at: datetime) -> Alert | None:
        """Idempotent: the first `seen` wins. None if the alert does not exist."""
        with self.session() as s, s.begin():
            row = s.get(AlertRow, alert_id)
            if row is None:
                return None
            if row.seen_at is None:
                row.seen_by = user
                row.seen_at = at
            return self._alert(row)

    # ------------------------------------------------------------ briefing cache
    def response_cache(self, now: Callable[[], datetime]) -> DbResponseCache:
        return DbResponseCache(self, now)


class DbResponseCache:
    """`llm.gemini.ResponseCache` backed by the `briefing_cache` table."""

    def __init__(self, repo: Repository, now: Callable[[], datetime]) -> None:
        self._repo = repo
        self._now = now  # the injected Clock's now

    def get(self, key: str) -> CacheEntry | None:
        with self._repo.session() as s:
            row = s.get(BriefingCacheRow, key)
            if row is None:
                return None
            return CacheEntry(
                schema_name=str(row.payload["schema_name"]),
                model=row.model,
                prompt_version=row.prompt_version,
                raw_text=str(row.payload["raw_text"]),
            )

    def put(self, key: str, entry: CacheEntry) -> None:
        try:
            with self._repo.session() as s, s.begin():
                if s.get(BriefingCacheRow, key) is not None:
                    return
                s.add(
                    BriefingCacheRow(
                        key=key,
                        model=entry.model,
                        prompt_version=entry.prompt_version,
                        payload={"schema_name": entry.schema_name, "raw_text": entry.raw_text},
                        created_at=self._now(),
                    )
                )
        except IntegrityError:
            LOG.debug("briefing cache race on %s", key[:12])
