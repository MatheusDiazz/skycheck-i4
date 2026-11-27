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
    AlternativeEvaluation,
    AlternativeOption,
    AlternativesResponse,
    Answer,
    ApprovedAlternative,
    Briefing,
    BriefingView,
    Color,
    CycleResult,
    Decision,
    DecisionRequest,
    DecisionSnapshot,
    Fact,
    Flight,
    FlightDetail,
    QuestionRequest,
    RosterUser,
    SeenRequest,
    worst,
)
from skycheck.core.alternatives import candidates, suggest
from skycheck.cycle import reage_result, schedule_error
from skycheck.hashing import sha256_of
from skycheck.llm.facts import facts_for_flight, flight_color
from skycheck.store.repo import (
    DecisionConflict,
    FlightDecisionState,
    Repository,
    SnapshotMismatch,
)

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


def departure_of(flight: Flight) -> datetime:
    """When the flight really leaves: the approved alternative's departure if there is one."""
    alt = flight.approved_alternative
    return alt.departure_at if alt is not None else flight.departure_at


def last_exit_of(flight: Flight) -> datetime:
    alt = flight.approved_alternative
    timings = alt.timings if alt is not None else flight.timings
    return timings[-1].exit_at if timings else departure_of(flight)


def time_state(detail: FlightDetail, data_now: datetime) -> str:
    """scheduled / airborne / landed at `data_now`, from the flight's own (or its approved
    alternative's) timings."""
    fl = detail.flight
    if departure_of(fl) > data_now:
        return "scheduled"
    return "airborne" if data_now <= last_exit_of(fl) else "landed"


def evaluate_approved(
    flight: Flight, state: FlightDecisionState, evaluator: AlternativeEvaluator
) -> ApprovedAlternative | None:
    """The approved alternative re-evaluated on the CURRENT cycle (any failure = red)."""
    choice = state.alternative
    if choice is None:
        return None
    candidate = flight.model_copy(
        update={"departure_at": choice.departure_at, "destination": choice.destination}
    )
    try:
        # non-strict: a segment that cannot be judged is red, the timings stay the real ones
        evaluated, colors = evaluator.with_segments(candidate)
        return ApprovedAlternative(
            departure_at=choice.departure_at,
            destination=choice.destination,
            route_id=evaluated.route_id,
            timings=list(evaluated.timings),
            status=evaluated.status,
            segment_colors=colors,
            decision_id=state.decision_id,
        )
    except Exception:  # unknown is red (rule 2)
        LOG.exception("approved alternative of %s could not be evaluated", flight.id)
        return ApprovedAlternative(
            departure_at=choice.departure_at,
            destination=choice.destination,
            route_id=flight.route_id,
            # only the COLOR goes red: the timings evaluated at decision time (verified
            # snapshot) keep an airborne alternative airborne and a flown one landed
            timings=list(state.alternative_timings),
            status="red",
            segment_colors={t.segment_id: "red" for t in state.alternative_timings},
            decision_id=state.decision_id,
        )


def overlay_state(
    detail: FlightDetail,
    states: Mapping[str, FlightDecisionState],
    data_now: datetime,
    evaluator: AlternativeEvaluator | None = None,
) -> FlightDetail:
    """Merge the human decision into the flight's state (rule 6: no implicit dispatch).

    - held stays held, whatever the clock says;
    - approved shows `approved` until departure, then the time-based airborne/landed. When a
      suggested ALTERNATIVE was approved the flight carries it (`approved_alternative`,
      re-evaluated on every served cycle), and departure/timings are the alternative's;
    - undecided stays `scheduled` even after its departure time: a flight a human never
      approved is never shown as airborne or landed. It can no longer be decided either
      (`departure_passed`), so it simply stays unflown. The `state` contract has no
      "missed" value; adding one is a `contract:` change.
    """
    decided = states.get(detail.flight.id)
    flight = detail.flight
    new: str
    if decided is not None and decided.state == "held":
        new = "held"
    elif decided is not None and decided.state == "approved":
        if decided.alternative is not None and evaluator is not None:
            flight = flight.model_copy(
                update={"approved_alternative": evaluate_approved(flight, decided, evaluator)}
            )
            alt = flight.approved_alternative
            if alt is not None:
                flight = flight.model_copy(update={"status": worst(flight.status, alt.status)})
        probe = detail.model_copy(update={"flight": flight})
        new = "approved" if departure_of(flight) > data_now else time_state(probe, data_now)
    else:
        new = "scheduled"
    if flight is detail.flight and new == flight.state:
        return detail
    return detail.model_copy(update={"flight": flight.model_copy(update={"state": new})})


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
        now = self.data_now(res)
        try:
            states = self.repo.flight_states([d.flight for d in res.flights], res.run_id or "")
        except SnapshotMismatch as exc:  # a decision record was altered: never serve its state
            LOG.error("decision integrity failure: %s", exc)
            raise HTTPException(503, detail="a stored decision failed its integrity check") from exc
        evaluator = AlternativeEvaluator(res, self._data_dir)
        details = [overlay_state(d, states, now, evaluator) for d in res.flights]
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
        self, res: CycleResult, detail: FlightDetail, chosen: AlternativeChoice, color: Color
    ) -> tuple[AlternativeOption, dict[str, Color]]:
        """The chosen alternative must be one the API suggests for this flight NOW (recomputed
        from the latest cycle). One that was valid but is no longer green is 409
        `alternative_changed` (the UI re-asks); a hand-made or unknown one is 422."""
        now = self.data_now(res)
        evaluator = AlternativeEvaluator(res, self._data_dir)
        base = detail.flight
        for opt in suggest(base, now, evaluator).options:
            if opt.departure_at == chosen.departure_at and opt.destination == chosen.destination:
                cand = base.model_copy(
                    update={"departure_at": opt.departure_at, "destination": opt.destination}
                )
                return opt, evaluator.detail(cand)[1]
        valid = any(
            base.departure_at + timedelta(minutes=shift) == chosen.departure_at
            and dest == chosen.destination
            for shift, dest, _route in candidates(base, now)
        )
        if valid:
            # valid but no longer among the suggestions (not green, or pushed out of the top
            # two by a better one): the UI re-asks, whatever the reason
            raise HTTPException(409, detail={"reason": "alternative_changed", "current": color})
        raise HTTPException(
            422, detail="alternative is not one of the options currently suggested for this flight"
        )

    # ------------------------------------------------------------ report
    def report_pdf(self, flight_id: str, decision_id: str) -> bytes:
        decision = self.repo.get_decision(
            decision_id, verify=False
        )  # a tampered row: MISMATCH page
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
        self.repo.put_snapshot(digest, snapshot, now, res.run_id or "")
        actions = self._decidable_actions(detail, now, color)
        return BriefingView(
            snapshot=snapshot,
            snapshot_sha256=digest,
            allowed_actions=actions,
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
    @staticmethod
    def _alternative_pending(flight: Flight, now: datetime) -> bool:
        alt = flight.approved_alternative
        return alt is not None and now < alt.departure_at

    def _decidable_actions(self, detail: FlightDetail, now: datetime, color: Color) -> list[Action]:
        """What the dispatcher may still do. The ORIGINAL plan is locked at its own departure:
        approve/override end there. If an approved alternative has not left yet, Hold stays."""
        fl = detail.flight
        if fl.state not in ("scheduled", "approved", "held"):
            return []
        if now < fl.departure_at:
            return allowed_actions(color)
        return ["hold"] if self._alternative_pending(fl, now) else []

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
        now = self.data_now(res)
        if req.alternative is None and now >= detail.flight.departure_at:
            # the ORIGINAL plan is locked at its own departure; only a Hold may follow while an
            # approved alternative is still waiting to leave
            hold_ok = req.action == "hold" and self._alternative_pending(detail.flight, now)
            if not hold_ok:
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
        if (
            repo.current_decision_id(detail.flight, res.run_id or "") != seen
        ):  # decided since this was served
            raise HTTPException(409, detail={"reason": "decided_since", "current": color})
        reason = (req.reason or "").strip() or None
        alternative: AlternativeChoice | None = None
        evaluation: AlternativeEvaluation | None = None
        action_color = color
        if req.alternative is not None:
            # An accepted alternative passed every check (green): the approve flow applies with
            # ITS color, so a plain approve suffices. The flight shown in the snapshot is
            # unchanged and stays red/yellow in the row (rule 7).
            opt, seg_colors = self._match_alternative(res, detail, req.alternative, color)
            alternative = AlternativeChoice(
                departure_at=opt.departure_at, destination=opt.destination
            )
            action_color = opt.status
            evaluation = AlternativeEvaluation(
                option=opt,
                segment_colors=seg_colors,
                cycle_id=res.cycle_id,
                evaluated_at=self.data_now(res),
            )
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
        if evaluation is not None:
            # what the server evaluated for the chosen alternative goes INTO the hashed snapshot
            snapshot = snapshot.model_copy(update={"alternative": evaluation})
            digest = sha256_of(snapshot)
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
                run_id=res.run_id or "",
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
