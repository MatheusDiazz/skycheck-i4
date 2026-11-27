"""Repository functions over the SQLAlchemy models. Sessions are per call (stateless)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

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
    Flight,
    FlightSegmentTiming,
)
from skycheck.hashing import sha256_of
from skycheck.llm.gemini import CacheEntry
from skycheck.sim.schedule import sim_day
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


SNAPSHOT_TTL = timedelta(hours=24)


def alternative_consistent(
    request_alternative: AlternativeChoice | None, snap: DecisionSnapshot
) -> bool:
    """The (unhashed) request column must say exactly what the hashed snapshot evaluated."""
    ev = snap.alternative
    if request_alternative is None or ev is None:
        return request_alternative is None and ev is None
    return (
        request_alternative.departure_at == ev.option.departure_at
        and request_alternative.destination == ev.option.destination
    )


def state_key(flight: Flight) -> str:
    """Identity of a scheduled flight: SIM day + id + departure minute. SIM ids repeat daily
    (SIM-121 exists every day), so keying by id alone let a rehearsal approval reappear."""
    dep = flight.departure_at.astimezone(UTC)
    return f"{sim_day(dep).isoformat()}:{flight.id}:{dep:%H%M}"


@dataclass(frozen=True)
class FlightDecisionState:
    state: str  # "approved" | "held"
    decision_id: str
    alternative: AlternativeChoice | None = None  # the approved alternative, if one was chosen
    # its timings as evaluated at decision time (from the verified snapshot): the fallback that
    # keeps an alternative airborne/landed correctly even when a later evaluation fails
    alternative_timings: tuple[FlightSegmentTiming, ...] = ()


class DecisionConflict(Exception):
    """The decision cannot be committed: the world moved after the dispatcher looked.

    `reason` is the API's 409 reason: `decided_since` or `stale_snapshot`.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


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
    def put_snapshot(
        self, sha256: str, snapshot: DecisionSnapshot, created_at: datetime, run_id: str = ""
    ) -> None:
        """Remember a served snapshot and which decision (if any) the flight had at that moment.

        Re-serving the same content refreshes both. Rows older than 24 h (data time) are pruned
        here, so the table cannot grow without bound.
        """
        with self.session() as s, s.begin():
            s.execute(
                sa.delete(ServedSnapshotRow).where(
                    ServedSnapshotRow.created_at < created_at - SNAPSHOT_TTL
                )
            )
            state = s.get(FlightStateRow, state_key(snapshot.flight))
            if state is not None and not self._applies(state, run_id):
                state = None
            seen = state.decision_id if state is not None else ""
            row = s.get(ServedSnapshotRow, sha256)
            if row is not None:
                row.seen_decision_id = seen
                row.created_at = created_at
                return
            s.add(
                ServedSnapshotRow(
                    sha256=sha256,
                    flight_id=snapshot.flight.id,
                    cycle_id=snapshot.cycle_id,
                    snapshot=snapshot.model_dump(mode="json"),
                    created_at=created_at,
                    seen_decision_id=seen,
                )
            )

    @staticmethod
    def _applies(row: FlightStateRow, run_id: str) -> bool:
        """A decision applies only inside the run it was made in. A replay restarted (even from
        the same start time) is a new run, so it does not inherit a rehearsal's decisions."""
        return row.run_id == run_id

    def snapshot_seen_decision(self, sha256: str) -> str | None:
        """The flight's decision id when this snapshot was last served ("" = none)."""
        with self.session() as s:
            row = s.get(ServedSnapshotRow, sha256)
            return None if row is None else row.seen_decision_id

    def snapshot_count(self) -> int:
        with self.session() as s:
            return int(s.scalar(sa.select(sa.func.count()).select_from(ServedSnapshotRow)) or 0)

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
    def add_decision(
        self,
        decision: Decision,
        state: str,
        *,
        seen_decision_id: str,
        snapshot_cycle_id: str,
        latest_cycle_id: Callable[[], str],
        run_id: str = "",
    ) -> None:
        """Insert the decision and update the flight's state in ONE transaction, compare-and-set.

        Committed only if (a) the flight's latest decision is still `seen_decision_id` (what the
        dispatcher saw; "" = none) and (b) the latest cycle, re-read just before the commit, is
        still the snapshot's. Otherwise nothing is written and `DecisionConflict` is raised.
        (a) is a conditional UPDATE (or an INSERT that the primary key arbitrates), so two
        concurrent decisions on one snapshot cannot both win on SQLite or PostgreSQL.
        """
        req = decision.request
        key = state_key(decision.snapshot.flight)
        try:
            with self.session() as s, s.begin():
                if seen_decision_id == "":
                    # rows of an earlier run never applied here: replace them
                    s.execute(
                        sa.delete(FlightStateRow).where(
                            FlightStateRow.flight_id == key, FlightStateRow.run_id != run_id
                        )
                    )
                    s.add(
                        FlightStateRow(
                            flight_id=key,
                            state=state,
                            decided_at=decision.created_at,
                            run_id=run_id,
                            decision_id=decision.id,
                        )
                    )
                    s.flush()  # a concurrent first decision loses on the primary key
                else:
                    res = s.execute(
                        sa.update(FlightStateRow)
                        .where(
                            FlightStateRow.flight_id == key,
                            FlightStateRow.run_id == run_id,
                            FlightStateRow.decision_id == seen_decision_id,
                        )
                        .values(
                            state=state,
                            decided_at=decision.created_at,
                            run_id=run_id,
                            decision_id=decision.id,
                        )
                    )
                    if res.rowcount != 1:  # type: ignore[attr-defined]
                        raise DecisionConflict("decided_since")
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
                if latest_cycle_id() != snapshot_cycle_id:  # re-read just before the commit
                    raise DecisionConflict("stale_snapshot")
        except IntegrityError as exc:
            raise DecisionConflict("decided_since") from exc

    def current_decision_id(self, flight: Flight, run_id: str) -> str:
        """The flight's latest decision id in run `run_id` ("" = none)."""
        with self.session() as s:
            row = s.get(FlightStateRow, state_key(flight))
            return row.decision_id if row is not None and self._applies(row, run_id) else ""

    def get_decision(self, decision_id: str, *, verify: bool = True) -> Decision | None:
        """One decision. `verify=False` skips the hash check (the PDF reports a mismatch
        instead of failing)."""
        with self.session() as s:
            row = s.get(DecisionRow, decision_id)
            return None if row is None else self._decision(row, verify=verify)

    @staticmethod
    def _decision(row: DecisionRow, *, verify: bool = True) -> Decision:
        snap = DecisionSnapshot.model_validate(row.snapshot)
        hash_ok = sha256_of(snap) == row.snapshot_sha256
        chosen = AlternativeChoice.model_validate(row.alternative) if row.alternative else None
        ok = hash_ok and alternative_consistent(chosen, snap)  # column edited after the fact?
        if verify and not ok:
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
            integrity_ok=ok,
        )

    def list_decisions(self, flight_id: str | None = None) -> list[Decision]:
        """Newest first."""
        q = sa.select(DecisionRow).order_by(DecisionRow.created_at.desc(), DecisionRow.id.desc())
        if flight_id:
            q = q.where(DecisionRow.flight_id == flight_id)
        with self.session() as s:
            # verify off: a tampered row is listed with integrity_ok=False, never a 500
            return [self._decision(r, verify=False) for r in s.scalars(q)]

    # ------------------------------------------------------------ flight state
    def flight_states(
        self,
        flights: Sequence[Flight],
        run_id: str,
        tampered: list[str] | None = None,
    ) -> dict[str, FlightDecisionState]:
        """flight id -> its human decision in run `run_id`, for the given scheduled flights.

        An approved alternative is read from the VERIFIED snapshot (hash and alternative column
        checked): a decision row that was altered raises `SnapshotMismatch` (never trusted). With
        `tampered` given, such a flight is instead treated as UNDECIDED and its decision id is
        appended to the list (the alert job must not go blind for every other flight)."""
        keys = {state_key(f): f.id for f in flights}
        out: dict[str, FlightDecisionState] = {}
        if not keys:
            return out
        with self.session() as s:
            q = sa.select(FlightStateRow).where(FlightStateRow.flight_id.in_(list(keys)))
            for r in s.scalars(q):
                if not self._applies(r, run_id):
                    continue
                alt = None
                timings: tuple[FlightSegmentTiming, ...] = ()
                if r.state == "approved":
                    d = s.get(DecisionRow, r.decision_id)
                    if d is not None:
                        try:
                            ev = self._decision(d).snapshot.alternative
                        except SnapshotMismatch:
                            if tampered is None:
                                raise
                            tampered.append(d.id)
                            continue
                        if ev is not None:
                            alt = AlternativeChoice(
                                departure_at=ev.option.departure_at,
                                destination=ev.option.destination,
                            )
                            timings = tuple(ev.option.timings)
                out[keys[r.flight_id]] = FlightDecisionState(r.state, r.decision_id, alt, timings)
        return out

    def held_flights(self, flights: Sequence[Flight], run_id: str) -> dict[str, str]:
        """flight id -> id of the decision that put it on hold."""
        return {
            fid: st.decision_id
            for fid, st in self.flight_states(flights, run_id).items()
            if st.state == "held"
        }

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
