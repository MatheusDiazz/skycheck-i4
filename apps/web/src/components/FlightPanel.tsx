import type { Fact, FlightDetail } from "../api";
import { formatLocalTime } from "../lib/feedAge";
import { altStateText, approvedAlt, cardRouteLabel, etaRows } from "../lib/flightView";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";
import { useBriefing } from "../hooks/useM4";
import { BriefingPanel } from "./BriefingPanel";
import { DecisionControls } from "./DecisionControls";
import { HitList } from "./SegmentDetail";
import { AlternativesPanel } from "./AlternativesPanel";
import { QuestionBox } from "./QuestionBox";

export function FlightPanel({
  detail,
  facts,
  onClose,
  lost = false,
}: {
  detail: FlightDetail;
  facts: Fact[];
  onClose: () => void;
  lost?: boolean;
}) {
  const f = detail.flight;
  const alt = approvedAlt(f);
  const briefing = useBriefing(f.id);
  // Flight detail facts first, then the cycle's.
  const allFacts = [...(detail.facts ?? []), ...facts];
  return (
    <section className="flight-panel" data-testid="flight-panel" aria-label={`Flight ${f.id} panel`}>
      <header>
        <h2>
          {f.id} <span className="sim-tag">SIM</span> {cardRouteLabel(f)}
        </h2>
        <button type="button" className="icon-btn" onClick={onClose} aria-label="Close flight panel">
          ×
        </button>
      </header>
      {lost && (
        <p className="err" data-testid="panel-lost">
          NO DATA: connection lost, treated as red.
        </p>
      )}
      {alt && (
        <p data-testid="panel-approved-alt">
          <strong>{altStateText(alt, f.state)}</strong>{" "}
          <span className={`color-chip color-${alt.status}`}>
            <span aria-hidden="true">{COLOR_ICON[alt.status]} </span>
            {COLOR_LABEL[alt.status]}
          </span>
        </p>
      )}
      <BriefingPanel
        view={briefing.data}
        pending={briefing.isPending}
        error={briefing.isError}
        extraFacts={allFacts}
      />
      <section className="eta-block" aria-label="Status at ETA">
        <h3>{alt ? "Status on the approved alternative" : "Status at this flight's ETAs"}</h3>
        <p className="eta-note">Not the status now.</p>
        <ol className="eta-list" data-testid="eta-list">
          {etaRows(detail).map((r) => (
            <li key={r.segmentId} data-testid="eta-row" className="eta-row">
              <strong className="eta-seg">{r.segmentId}</strong> · {formatLocalTime(r.enterAt)} to {formatLocalTime(r.exitAt)}{" "}
              <span className={`color-chip color-${r.color}`}>
                <span aria-hidden="true">{COLOR_ICON[r.color]} </span>
                {r.label}
              </span>
              {r.status === null && r.fromAlternative ? null : r.status === null ? (
                <p className="err">No data: no status at this ETA, treated as red.</p>
              ) : (
                <HitList status={r.status} facts={allFacts} />
              )}
            </li>
          ))}
        </ol>
      </section>
      <QuestionBox key={`q-${f.id}`} flightId={f.id} extraFacts={allFacts} />
      {f.state === "scheduled" && f.status !== "green" && <AlternativesPanel key={`a-${f.id}`} flightId={f.id} />}
      <DecisionControls flightId={f.id} view={briefing.data} />
    </section>
  );
}
