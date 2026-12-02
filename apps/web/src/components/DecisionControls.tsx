import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { BriefingView, DecisionAction, DecisionRequest, HoldReasonCode } from "../api";
import {
  COLOR_CHANGED_MESSAGE,
  conflictMessage,
  conflictReason,
  errorDetail,
  isConflict,
  postDecision,
} from "../api/m4";
import { SourcesInUse } from "./ThresholdSource";
import { useRoster } from "../hooks/useM4";
import { alternativeFor, HOLD_CODES, HOLD_LABELS, actionButtons, canSubmit, supervisorChoices } from "../lib/decisionView";
import { useDecisionModal } from "../store/decisionModal";
import { useUser } from "../store/user";
import { useAlternative } from "../store/alternative";
import { reportUrl } from "../api/m9";
import { formatLocalTime, formatUtcTime } from "../lib/feedAge";

export { COLOR_CHANGED_MESSAGE };

/** Why no decision is possible, from the flight in the snapshot (the server sends no reason). */
export function noDecisionReason(view: BriefingView): string {
  const f = view.snapshot.flight;
  if (f.state !== "scheduled") return `flight is ${f.state}`;
  if (Date.parse(f.departure_at) <= Date.parse(view.snapshot.valid_at)) return "departure time has passed";
  return "the server allows no action right now";
}

function Modal({ title, sim, onCancel, children }: { title: string; sim: boolean; onCancel: () => void; children: React.ReactNode }) {
  return (
    <div className="modal-backdrop">
      <div className="modal" role="dialog" aria-modal="true" aria-label={title} data-testid="decision-modal">
        <h3>
          {title}{" "}
          {sim && (
            <span className="sim-tag" data-testid="modal-sim-tag">
              SIM
            </span>
          )}
        </h3>
        {children}
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </div>
  );
}

export function DecisionControls({ flightId, view, pending = false }: { flightId: string; view: BriefingView | undefined; pending?: boolean }) {
  const user = useUser((s) => s.user);
  const roster = useRoster();
  const qc = useQueryClient();
  const [action, setAction] = useState<DecisionAction | null>(null);
  const [reason, setReason] = useState("");
  const [holdCode, setHoldCode] = useState<HoldReasonCode | "">("");
  const [confirmer, setConfirmer] = useState("");
  const [viaAlt, setViaAlt] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [lastDecisionId, setLastDecisionId] = useState<string | null>(null);
  const chosen = useAlternative((s) => (s.flightId === flightId ? s.choice : null));
  const clearAlt = useAlternative((s) => s.clear);
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const setModalOpen = useDecisionModal((s) => s.setOpen);
  useEffect(() => {
    setModalOpen(action !== null);
    return () => setModalOpen(false);
  }, [action, setModalOpen]);

  const close = () => {
    setAction(null);
    setViaAlt(false);
    setReason("");
    setHoldCode("");
    setConfirmer("");
    setError(null);
  };

  const refresh = () =>
    Promise.all([
      qc.invalidateQueries({ queryKey: ["briefing", flightId] }),
      qc.invalidateQueries({ queryKey: ["flights"] }),
      qc.invalidateQueries({ queryKey: ["decisions"] }),
      qc.invalidateQueries({ queryKey: ["alerts"] }),
    ]);

  const mutation = useMutation({
    mutationFn: (body: DecisionRequest) => postDecision(flightId, body),
    onSuccess: async (d) => {
      close();
      setConflict(false);
      setLastDecisionId(d.id);
      clearAlt();
      setNotice(`Recorded: ${d.request.action} by ${d.request.user}.`);
      await refresh();
    },
    onError: async (e) => {
      if (isConflict(e)) {
        close();
        setNotice(conflictMessage(conflictReason(e)));
        setConflict(true);
        await refresh();
      } else {
        setError(errorDetail(e));
      }
    },
  });

  const buttons = actionButtons(view);
  const needsReason = (view?.approve_needs_reason ?? false) && !viaAlt; // a chosen alternative: reason optional
  const supervisors = supervisorChoices(roster.data, user);
  const ready =
    action !== null && canSubmit({ action, reason, holdCode, confirmer, user, needsReason: needsReason });

  const submit = () => {
    if (!view || !user || !action || !ready) return;
    const sup = supervisors.find((s) => s.name === confirmer);
    mutation.mutate({
      action,
      reason: reason.trim() || null,
      hold_reason_code: action === "hold" ? (holdCode || null) : null,
      user: user.name,
      role: user.role,
      confirmed_by: action === "override_approve" ? (sup?.name ?? null) : null,
      confirmed_by_role: action === "override_approve" && sup ? "supervisor" : null,
      alternative: alternativeFor(action, viaAlt, chosen),
      shown_snapshot_sha256: view.snapshot_sha256,
    });
  };

  const needsTypedReason = action === "override_approve" || (action === "approve" && needsReason);

  return (
    <section className="decision-controls" data-testid="decision-controls" aria-label="Decision">
      <h3>Dispatcher decision</h3>
      {notice && (
        <p className={conflict ? "err" : "muted"} role="status" data-testid="decision-notice">
          {notice}
        </p>
      )}
      {lastDecisionId && !conflict && (
        <p>
          <a href={reportUrl(flightId, lastDecisionId)} target="_blank" rel="noreferrer" data-testid="report-link-new">
            Download report (PDF)
          </a>
          <SourcesInUse statuses={view?.snapshot.statuses} />
        </p>
      )}
      {chosen && (
        <p data-testid="chosen-alternative">
          Alternative chosen: depart {formatLocalTime(chosen.departure_at)} to {chosen.destination} (travels with your decision){" "}
          <button type="button" className="link" onClick={clearAlt}>
            clear
          </button>
        </p>
      )}
      {buttons.length > 0 && !user && <p className="muted">Select your name in the top bar to record a decision.</p>}
      {!view && (
        <p className="muted" role="status">
          {pending ? "Actions will appear after the briefing loads." : "A current briefing is required to record a decision."}
        </p>
      )}
      <div className="buttons">
        {buttons.map((b) => (
          <button
            key={b.action}
            type="button"
            disabled={!user}
            data-testid={`btn-${b.action}`}
            onClick={() => {
              setNotice(null);
              setConflict(false);
              setViaAlt(false);
              setAction(b.action);
            }}
          >
            {b.label}
          </button>
        ))}
        {chosen && view && user && (
          <button
            type="button"
            data-testid="btn-approve-alternative"
            onClick={() => {
              setNotice(null);
              setConflict(false);
              setViaAlt(true);
              setAction("approve");
            }}
          >
            Approve alternative ({formatUtcTime(chosen.departure_at)} to {chosen.destination})
          </button>
        )}
        {view && buttons.length === 0 && (
          <span className="muted" data-testid="no-decision">
            No decision possible: {noDecisionReason(view)}
          </span>
        )}
      </div>
      {action && (
        <Modal
          sim={view?.snapshot.flight.sim ?? false}
          title={
            action === "approve"
              ? needsReason
                ? "Approve with caution"
                : "Confirm approval"
              : action === "hold"
                ? "Hold flight"
                : "Override a NO-GO (supervisor confirmation)"
          }
          onCancel={close}
        >
          {action === "approve" && viaAlt && chosen && (
            <p data-testid="alt-approve-note">
              Approve flight {flightId} for the alternative: depart {formatLocalTime(chosen.departure_at)} (
              {formatUtcTime(chosen.departure_at)}) to {chosen.destination}.
            </p>
          )}
          {action === "approve" && !viaAlt && !needsReason && <p>Approve flight {flightId}? Conditions are GO.</p>}
          {action === "approve" && needsReason && <p>Conditions are CAUTION. A typed reason is required.</p>}
          {action === "override_approve" && (
            <p className="err">
              Conditions are NO-GO. A typed reason and a different supervisor are required.
            </p>
          )}
          {action === "hold" && (
            <label>
              Hold reason
              <select
                value={holdCode}
                onChange={(e) => setHoldCode(e.target.value as HoldReasonCode | "")}
                data-testid="hold-code"
              >
                <option value="">Select…</option>
                {HOLD_CODES.map((c) => (
                  <option key={c} value={c}>
                    {HOLD_LABELS[c]}
                  </option>
                ))}
              </select>
            </label>
          )}
          {(needsTypedReason || action === "hold" || viaAlt) && (
            <label>
              {action === "hold" || viaAlt ? "Reason (optional)" : "Reason"}
              <textarea
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                data-testid="decision-reason"
                rows={3}
              />
            </label>
          )}
          {action === "override_approve" && (
            <label>
              Supervisor confirming
              <select value={confirmer} onChange={(e) => setConfirmer(e.target.value)} data-testid="confirmer">
                <option value="">Select a supervisor…</option>
                {supervisors.map((s) => (
                  <option key={s.name} value={s.name}>
                    {s.name} (supervisor)
                  </option>
                ))}
              </select>
              {supervisors.length === 0 && <span className="err"> No other supervisor available.</span>}
            </label>
          )}
          {error && (
            <p className="err" role="alert" data-testid="decision-error">
              {error}
            </p>
          )}
          <button type="button" disabled={!ready || mutation.isPending} onClick={submit} data-testid="decision-submit">
            {action === "hold" ? "Hold flight" : action === "override_approve" ? "Override and approve" : "Approve"}
          </button>
        </Modal>
      )}
    </section>
  );
}
