import type { Decision } from "../api";
import { reportUrl } from "../api/m9";
import { useDecisions } from "../hooks/useM4";
import { shortSha } from "../lib/decisionView";
import { HOLD_LABELS } from "../lib/decisionView";
import { formatLocalTime } from "../lib/feedAge";
import { SourcesInUse } from "./ThresholdSource";
import { approvedAltText, decisionAlt } from "../lib/flightView";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";

export function DecisionRow({ d }: { d: Decision }) {
  const r = d.request;
  const color = d.snapshot.flight.status;
  const alt = decisionAlt(d);
  return (
    <li data-testid="decision-row">
      <div>
        <strong>{d.flight_id}</strong>
        {d.snapshot.flight.sim && <span className="sim-tag">SIM</span>}{" "}
        <span className={`color-chip color-${color}`}>
          <span aria-hidden="true">{COLOR_ICON[color]} </span>
          {COLOR_LABEL[color]}
        </span>{" "}
        {r.action === "override_approve" ? "OVERRIDE APPROVE" : r.action.toUpperCase()} · {formatLocalTime(d.created_at)}
      </div>
      {d.integrity_ok === false && (
        <div role="alert" className="muted" data-testid="decision-integrity-failed">
          <strong>Integrity check failed:</strong> this record no longer matches its stored hash.
        </div>
      )}
      {alt && (
        <div data-testid="decision-alt">
          {approvedAltText(alt)}{" "}
          <span className={`color-chip color-${alt.status}`}>
            <span aria-hidden="true">{COLOR_ICON[alt.status]} </span>
            {COLOR_LABEL[alt.status]}
          </span>
        </div>
      )}
      <div>
        by {r.user} ({r.role})
        {r.confirmed_by && ` · confirmed by ${r.confirmed_by}`}
      </div>
      {(r.hold_reason_code || r.reason) && (
        <div className="muted">
          {r.hold_reason_code && HOLD_LABELS[r.hold_reason_code]}
          {r.hold_reason_code && r.reason && ": "}
          {r.reason}
        </div>
      )}
      <div className="muted">
        sha256 <code title={d.snapshot_sha256}>{shortSha(d.snapshot_sha256)}</code>{" "}
        <button
          type="button"
          className="link"
          aria-label={`Copy hash for ${d.flight_id}`}
          onClick={() => void navigator.clipboard?.writeText(d.snapshot_sha256)}
        >
          copy
        </button>
      </div>
      <div>
        <a href={reportUrl(d.flight_id, d.id)} target="_blank" rel="noreferrer" data-testid="report-link">
          Download report (PDF)
        </a>
        <SourcesInUse statuses={d.snapshot.statuses} />
      </div>
    </li>
  );
}

export function DecisionLog() {
  const q = useDecisions();
  const rows = [...(q.data ?? [])].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  return (
    <section data-testid="decision-log" aria-label="Decision log">
      <h3>Decision log</h3>
      {q.isError && <p className="err">Decision log unavailable</p>}
      {q.data && rows.length === 0 && <p className="muted">No decisions yet.</p>}
      <ul className="log-list">
        {rows.map((d) => (
          <DecisionRow key={d.id} d={d} />
        ))}
      </ul>
    </section>
  );
}
