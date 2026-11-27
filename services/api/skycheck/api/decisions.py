"""Briefing view, decisions and alert acknowledgement: where safety rules 6 and 7 are enforced.

The UI is never trusted. For every decision this module:

1. resolves the user and the confirmer in the SERVER roster (the client's role claims are
   checked, `confirmed_by_role` is ignored and looked up);
2. finds the snapshot the dispatcher saw by its hash (unknown -> 409);
3. recomputes the flight's color NOW from the latest (re-aged) CycleResult and answers 409 if it
   differs from the snapshot's, or if the action does not fit that color;
4. stores the decision with the full snapshot and a SHA-256 recomputed on the server.

Nothing here approves or holds a flight by itself: every state change is a human request.
"""

from __future__ import annotations

import importlib
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException

from skycheck.api import question as question_mod
from skycheck.api.alternatives import AlternativeEvaluator
from skycheck.api.report import render_report
from skycheck.api.roster import Roster, same_person
from skycheck.clock import Clock
from skycheck.config import get_settings
from skycheck.contracts import (
    Alert,
    AlternativeChoice,
    AlternativeOption,
    AlternativesResponse,
    Answer,
    Briefing,
    BriefingView,
    Color,
    CycleResult,
    Decision,
    DecisionRequest,
    DecisionSnapshot,
    Fact,
    FlightDetail,
    QuestionRequest,
    RosterUser,
    SeenRequest,
)
from skycheck.core.alternatives import suggest
from skycheck.cycle import reage_result, schedule_error
from skycheck.hashing import sha256_of
from skycheck.llm.facts import facts_for_flight, flight_color
from skycheck.store.repo import DecisionConflict, Repository, SnapshotMismatch

LOG = logging.getLogger(__name__)

Action = Literal["approve", "hold", "override_approve"]
BriefingWriter = Callable[..., Briefing]
ALLOWED: dict[Color, list[Action]] = {
    "green": ["approve", "hold"],
    "yellow": ["approve", "hold"],  # approve needs a typed reason
    "red": ["hold", "override_approve"],  # approving needs a supervisor (rule 6)
}


def allowed_actions(color: Color) -> list[Action]:
    return list(ALLOWED[color])


def _make_briefing(
    detail: FlightDetail,
    facts: Sequence[Fact],
    color: Color,
    segment_colors: Mapping[str, Color],
    *,
    provider: Any,
    cache: Any,
    now: datetime,
    flight_id: str,
) -> Briefing:
    """Adapter to `skycheck.llm.briefing.write_briefing` (owned by the LLM lane)."""
    module = importlib.import_module("skycheck.llm.briefing")
    briefing = module.write_briefing(
        detail,
        facts,
        color,
        segment_colors,
        provider=provider,
        cache=cache,
        now=now,
        flight_id=flight_id,
    )
    return Briefing.model_validate(briefing)


def fallback_briefing(
    flight_id: str, facts: list[Fact], now: datetime, reason: str, model: str = "none"
) -> Briefing:
    return Briefing(
        flight_id=flight_id,
        generated_at=now,
        sentences=[],
        facts=facts,
        fallback=True,
        fallback_reason=reason,
        model=model,
    )


def time_state(detail: FlightDetail, data_now: datetime) -> str:
    """scheduled / airborne / landed at `data_now`, from the flight's own timings."""
    fl = detail.flight
    if fl.departure_at > data_now:
        return "scheduled"
    last_exit = fl.timings[-1].exit_at if fl.timings else fl.departure_at
    return "airborne" if data_now <= last_exit else "landed"


def departed(detail: FlightDetail, data_now: datetime) -> bool:
    """True once data time reaches the departure: nothing can be decided any more."""
    return data_now >= detail.flight.departure_at


def overlay_state(
    detail: FlightDetail, states: Mapping[str, str], data_now: datetime
) -> FlightDetail:
    """Merge the human decision into the flight's state (rule 6: no implicit dispatch).

    - held stays held, whatever the clock says;
    - approved shows `approved` until departure, then the time-based airborne/landed;
    - undecided stays `scheduled` even after its departure time: a flight a human never
      approved is never shown as airborne or landed. It can no longer be decided either
      (`departure_passed`), so it simply stays unflown. The `state` contract has no
      "missed" value; adding one is a `contract:` change.
    """
    decided = states.get(detail.flight.id)
    new: str
    if decided == "held":
        new = "held"
    elif decided == "approved":
        new = "approved" if detail.flight.departure_at > data_now else time_state(detail, data_now)
    else:
        new = "scheduled"
    if new == detail.flight.state:
        return detail
    return detail.model_copy(update={"flight": detail.flight.model_copy(update={"state": new})})


def current_color(detail: FlightDetail) -> Color:
    return flight_color(detail.flight, detail.statuses_at_eta)


def snapshot_color(snapshot: DecisionSnapshot) -> Color:
    return flight_color(snapshot.flight, snapshot.statuses)


class DecisionService:
    def __init__(
        self,
        *,
        repo_factory: Callable[[], Repository],
        latest: Callable[[], CycleResult],
        clock: Clock,
        roster: Roster,
        provider_factory: Callable[[], Any],
        briefing_writer: BriefingWriter = _make_briefing,
        data_dir: Path | None = None,
    ) -> None:
        self._data_dir = data_dir or get_settings().data_dir
        self._repo_factory = repo_factory
        self._latest = latest
        self._clock = clock
        self.roster = roster
        self._provider_factory = provider_factory
        self._write = briefing_writer

    @property
    def repo(self) -> Repository:
        return self._repo_factory()

    # ------------------------------------------------------------ flights
    def data_now(self, res: CycleResult) -> datetime:
        """DATA time (replay-aware): the cycle's valid_at plus the wall time since it was written.
        Briefing ages, departure checks and flight states all use this one clock."""
        return res.valid_at + max(timedelta(0), self._clock.now() - res.written_at)

    def flights(self) -> tuple[CycleResult, list[FlightDetail]]:
        """Re-aged result and its flights with human decisions overlaid, in departure order."""
        res = reage_result(self._latest(), self._clock.now())
        if not res.flights:
            # An empty list must never mean "the schedule broke": say so (503) and log it.
            reason = schedule_error(res.valid_at, self._data_dir)
            if reason is not None:
                LOG.error("flights unavailable: %s", reason)
                raise HTTPException(503, detail=f"flights unavailable: {reason}")
        states = self.repo.flight_states()
        now = self.data_now(res)
        details = [overlay_state(d, states, now) for d in res.flights]
        details.sort(key=lambda d: (d.flight.departure_at, d.flight.id))
        return res, details

    def _find(self, flight_id: str) -> tuple[CycleResult, FlightDetail]:
        res, details = self.flights()
        for d in details:
            if d.flight.id == flight_id:
                return res, d
        raise HTTPException(404, detail=f"unknown flight {flight_id!r}")

    # ------------------------------------------------------------ alternatives
    def _options(self, res: CycleResult, detail: FlightDetail) -> AlternativesResponse:
        """What the API would suggest for this flight right now (recomputed every time)."""
        return suggest(detail.flight, self.data_now(res), AlternativeEvaluator(res, self._data_dir))

    def alternatives(self, flight_id: str) -> AlternativesResponse:
        """Proposals only (rule 6): nothing is written and no flight changes state."""
        res, detail = self._find(flight_id)
        return self._options(res, detail)

    def _match_alternative(
        self, res: CycleResult, detail: FlightDetail, chosen: AlternativeChoice
    ) -> AlternativeOption:
        """The chosen alternative must be one the API suggests for this flight NOW (recomputed
        from the latest cycle); a hand-made or outdated one is refused (422)."""
        for opt in self._options(res, detail).options:
            if opt.departure_at == chosen.departure_at and opt.destination == chosen.destination:
                return opt
        raise HTTPException(
            422, detail="alternative is not one of the options currently suggested for this flight"
        )

    # ------------------------------------------------------------ report
    def report_pdf(self, flight_id: str, decision_id: str) -> bytes:
        decision = next(
            (d for d in self.repo.list_decisions(flight_id) if d.id == decision_id), None
        )
        if decision is None or decision.flight_id != flight_id:
            raise HTTPException(404, detail=f"unknown decision {decision_id!r} for {flight_id!r}")
        return render_report(decision, self._clock.now())

    # ------------------------------------------------------------ briefing
    def briefing_view(self, flight_id: str) -> BriefingView:
        res, detail = self._find(flight_id)
        # Stamped in DATA time (replay-aware), so fact ages ("12 min old") are right in replay.
        now = self.data_now(res)
        try:
            facts = facts_for_flight(res, detail.flight, detail.statuses_at_eta)
        except Exception as exc:  # no evidence, no decision: never an empty "all clear"
            LOG.exception("facts for %s failed", flight_id)
            raise HTTPException(503, detail="facts unavailable for this flight") from exc
        color = current_color(detail)
        seg_colors: dict[str, Color] = {s.segment_id: s.color for s in detail.statuses_at_eta}
        try:
            briefing = self._write(
                detail,
                facts,
                color,
                seg_colors,
                provider=self._provider_factory(),
                cache=self.repo.response_cache(self._clock.now),
                now=now,
                flight_id=flight_id,
            )
        except Exception as exc:  # any failure -> the plain fact list (rule 4); never retry loops
            LOG.warning(
                "briefing for %s failed (%s); fact list only", flight_id, type(exc).__name__
            )
            briefing = fallback_briefing(
                flight_id, facts, now, f"briefing unavailable ({type(exc).__name__})"
            )
        snapshot = DecisionSnapshot(
            cycle_id=res.cycle_id,
            valid_at=res.valid_at,
            flight=detail.flight,
            statuses=detail.statuses_at_eta,
            facts=facts,
            briefing=briefing,
        )
        digest = sha256_of(snapshot)
        self.repo.put_snapshot(digest, snapshot, now)
        decidable = not departed(detail, now) and detail.flight.state in (
            "scheduled",
            "approved",
            "held",
        )
        return BriefingView(
            snapshot=snapshot,
            snapshot_sha256=digest,
            allowed_actions=allowed_actions(color) if decidable else [],
            approve_needs_reason=color == "yellow",
        )

    # ------------------------------------------------------------ question
    def question(self, flight_id: str, req: QuestionRequest) -> Answer:
        """Answer a question from the same facts and colors the briefing shows. Never writes a
        decision or changes a flight (rule 6)."""
        res, detail = self._find(flight_id)
        now = self.data_now(res)
        try:
            facts = facts_for_flight(res, detail.flight, detail.statuses_at_eta)
        except Exception as exc:  # no evidence, no answer
            LOG.exception("facts for %s failed", flight_id)
            raise HTTPException(503, detail="facts unavailable for this flight") from exc
        color = current_color(detail)
        seg_colors: dict[str, Color] = {s.segment_id: s.color for s in detail.statuses_at_eta}
        try:
            return question_mod.answer(
                detail,
                req.question,
                result=res,
                facts=facts,
                color=color,
                segment_colors=seg_colors,
                provider=self._provider_factory(),
                cache=self.repo.response_cache(self._clock.now),
                now=now,
                data_dir=self._data_dir,
            )
        except Exception as exc:  # any failure -> the plain fact list (rule 4)
            LOG.warning("answer for %s failed (%s); fact list only", flight_id, type(exc).__name__)
            return Answer(
                flight_id=flight_id,
                question=req.question,
                generated_at=now,
                sentences=[],
                facts=facts,
                what_if=None,
                fallback=True,
                fallback_reason=f"answer unavailable ({type(exc).__name__})",
                model="none",
            )

    # ------------------------------------------------------------ decisions
    def _identity(self, req: DecisionRequest) -> tuple[RosterUser, RosterUser | None]:
        user = self.roster.lookup(req.user)
        if user is None:
            raise HTTPException(403, detail="unknown user (not in the roster)")
        if user.role != req.role:
            raise HTTPException(403, detail=f"{user.name} is a {user.role}, not a {req.role}")
        if req.action != "override_approve":
            return user, None
        assert req.confirmed_by is not None  # the contract guarantees it for overrides
        confirmer = self.roster.lookup(req.confirmed_by)
        if confirmer is None:
            raise HTTPException(422, detail="confirmed_by is not in the roster")
        if confirmer.role != "supervisor":  # the client's confirmed_by_role is never trusted
            raise HTTPException(403, detail=f"{confirmer.name} is not a supervisor")
        if same_person(req.user, req.confirmed_by) or same_person(user.name, confirmer.name):
            raise HTTPException(
                422, detail="the confirming supervisor must be a different person (rule 6)"
            )
        return user, confirmer

    def decide(self, flight_id: str, req: DecisionRequest) -> Decision:
        res, detail = self._find(flight_id)
        user, confirmer = self._identity(req)
        if req.alternative is not None and req.action != "approve":
            raise HTTPException(422, detail="an alternative can only be approved, not held")
        repo = self.repo
        try:
            snapshot = repo.get_snapshot(req.shown_snapshot_sha256, flight_id)
        except SnapshotMismatch as exc:
            LOG.error("served snapshot %s no longer matches its hash", req.shown_snapshot_sha256)
            raise HTTPException(
                409, detail={"reason": "snapshot_corrupt", "current": current_color(detail)}
            ) from exc
        color = current_color(detail)
        if snapshot is None:
            raise HTTPException(409, detail={"reason": "unknown_snapshot", "current": color})
        if departed(detail, self.data_now(res)):  # whatever the overlaid state
            raise HTTPException(409, detail={"reason": "departure_passed", "current": color})
        if detail.flight.state not in ("scheduled", "approved", "held"):
            raise HTTPException(409, detail={"reason": "flight_departed", "current": color})
        if snapshot_color(snapshot) != color:
            raise HTTPException(
                409,
                detail={
                    "reason": "color_changed",
                    "current": color,
                    "shown": snapshot_color(snapshot),
                },
            )
        if snapshot.cycle_id != res.cycle_id:  # a newer cycle: the UI refetches and asks again
            raise HTTPException(
                409,
                detail={
                    "reason": "stale_snapshot",
                    "current": color,
                    "shown_cycle": snapshot.cycle_id,
                    "current_cycle": res.cycle_id,
                },
            )
        seen = repo.snapshot_seen_decision(req.shown_snapshot_sha256) or ""
        if repo.current_decision_id(flight_id) != seen:  # decided since this was served
            raise HTTPException(409, detail={"reason": "decided_since", "current": color})
        reason = (req.reason or "").strip() or None
        alternative: AlternativeChoice | None = None
        action_color = color
        if req.alternative is not None:
            # An accepted alternative passed every check (green): the approve flow applies with
            # ITS color, so a plain approve suffices. The flight shown in the snapshot is
            # unchanged and stays red/yellow in the row (rule 7).
            opt = self._match_alternative(res, detail, req.alternative)
            alternative = AlternativeChoice(
                departure_at=opt.departure_at, destination=opt.destination
            )
            action_color = opt.status
        if req.action not in allowed_actions(action_color):
            raise HTTPException(
                409,
                detail={
                    "reason": "action_not_allowed",
                    "current": color,
                    "allowed_actions": allowed_actions(action_color),
                },
            )
        if req.action == "approve" and action_color == "yellow" and reason is None:
            raise HTTPException(422, detail="approving on yellow needs a typed reason")
        if req.action == "override_approve" and reason is None:
            raise HTTPException(422, detail="override needs a typed reason")

        normalized = DecisionRequest.model_validate(
            {
                "action": req.action,
                "reason": reason,
                "hold_reason_code": req.hold_reason_code if req.action == "hold" else None,
                "user": user.name,
                "role": user.role,
                "confirmed_by": confirmer.name if confirmer else None,
                "confirmed_by_role": "supervisor" if confirmer else None,
                "alternative": alternative,
                "shown_snapshot_sha256": req.shown_snapshot_sha256,
            }
        )
        digest = sha256_of(snapshot)
        if digest != req.shown_snapshot_sha256:  # belt and braces: get_snapshot already checks
            raise HTTPException(409, detail={"reason": "unknown_snapshot", "current": color})
        decision = Decision(
            id=f"D-{uuid.uuid4().hex[:12]}",
            flight_id=flight_id,
            request=normalized,
            created_at=self._clock.now(),
            snapshot=snapshot,
            snapshot_sha256=digest,
        )
        try:
            repo.add_decision(
                decision,
                "held" if req.action == "hold" else "approved",
                seen_decision_id=seen,
                snapshot_cycle_id=snapshot.cycle_id,
                latest_cycle_id=lambda: self._latest().cycle_id,
            )
        except DecisionConflict as exc:  # lost a race: nothing was written
            raise HTTPException(409, detail={"reason": exc.reason, "current": color}) from exc
        return decision

    def decisions(self) -> list[Decision]:
        return self.repo.list_decisions()

    # ------------------------------------------------------------ alerts
    def alerts(self) -> list[Alert]:
        return self.repo.list_alerts()

    def mark_seen(self, alert_id: str, body: SeenRequest) -> Alert:
        user = self.roster.lookup(body.user)
        if user is None or user.role != body.role:
            raise HTTPException(403, detail="unknown user or role mismatch")
        alert = self.repo.mark_seen(alert_id, user.name, self._clock.now())
        if alert is None:
            raise HTTPException(404, detail=f"unknown alert {alert_id!r}")
        return alert
