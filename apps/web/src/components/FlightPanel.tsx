import type { Fact, FlightDetail } from "../api";
import { formatLocalTime } from "../lib/feedAge";
import { altStateText, approvedAlt, cardRouteLabel, etaRows } from "../lib/flightView";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";
import { useBriefing } from "../hooks/useM4";
import { useInspectionWallTime } from "../hooks/useInspection";
import { useDecisionModal } from "../store/decisionModal";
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
  const paused = useInspectionWallTime() !== undefined;
  const modalOpen = useDecisionModal((s) => s.open);
  const briefingView = briefing.isFetching || briefing.isError ? undefined : briefing.data;
  // Flight detail facts first, then the cycle's.
  const allFacts = [...(detail.facts ?? []), ...facts];
  return (
    <section className="flight-panel" data-testid="flight-panel" aria-label={`Flight ${f.id} panel`}>
      <header>
        <h2>
          {f.id} <span className="sim-tag">SIM</span>
          <span className="flight-panel-route">{cardRouteLabel(f)}</span>
        </h2>
        <button type="button" onClick={onClose} aria-label="Close flight panel">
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
      {paused ? (
        <p className="inspection-status" data-testid="inspection-read-only">Resume replay to record a decision or request a briefing.</p>
      ) : (
        <DecisionControls key={`decision-${f.id}`} flightId={f.id} view={briefingView} pending={briefing.isFetching} />
      )}
      {!paused && <div className="briefing-request">
        <button
          type="button"
          disabled={briefing.isFetching || modalOpen}
          data-testid="generate-briefing"
          onClick={() => void briefing.refetch({ cancelRefetch: false })}
        >
          {briefing.isFetching ? "Generating briefing…" : briefingView ? "Generate new briefing" : "Generate briefing"}
        </button>
      </div>}
      {(briefing.isFetching || briefing.isError || briefingView) && (
        <BriefingPanel
          view={briefingView}
          pending={briefing.isFetching}
          error={briefing.isError}
          extraFacts={allFacts}
        />
      )}
      <h3>{alt ? "Approved alternative" : "Route status at arrival times"}</h3>
      <ol className="flight-eta-list" data-testid="eta-list">
        {etaRows(detail).map((r) => (
          <li key={r.segmentId} data-testid="eta-row">
            <div className="flight-eta-row">
              <div>
                <strong>{r.segmentId}</strong>
                <div className="muted">{formatLocalTime(r.enterAt)} – {formatLocalTime(r.exitAt)}</div>
              </div>
              <span className={`color-chip color-${r.color}`}>
                <span aria-hidden="true">{COLOR_ICON[r.color]} </span>
                {r.label}
              </span>
            </div>
            {!!r.status?.hits?.length && (
              <details className="flight-disclosure">
                <summary>{r.status.hits.find((hit) => hit.color === r.color)?.message ?? "Rule details"}</summary>
                <HitList status={r.status} facts={allFacts} />
              </details>
            )}
          </li>
        ))}
      </ol>
      {!paused && f.state === "scheduled" && f.status !== "green" && <AlternativesPanel key={`a-${f.id}`} flightId={f.id} />}
      {!paused && <details key={`question-${f.id}`} className="flight-disclosure flight-question">
        <summary>Ask a question</summary>
        <QuestionBox flightId={f.id} extraFacts={allFacts} />
      </details>}
    </section>
  );
}
