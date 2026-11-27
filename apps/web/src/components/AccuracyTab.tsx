import { useQuery } from "@tanstack/react-query";
import type { AccuracyEval } from "../api";
import { fetchAccuracy } from "../api/m9";
import { formatBaseline, formatMetricValue, formatTarget, orderMetrics, setSizeText } from "../lib/accuracyView";

function EvalCard({ ev }: { ev: AccuracyEval }) {
  return (
    <article className="eval-card" data-testid="eval-card" aria-label={ev.title}>
      <h3>{ev.title}</h3>
      <p className="muted" data-testid="eval-meta">
        Test period: {ev.test_period} · Set size: {setSizeText(ev.set_size)}
        {ev.model && ` · model ${ev.model}`}
        {ev.targets_met !== null && (ev.targets_met ? " · targets met ✓" : " · targets NOT met ✗")}
      </p>
      {ev.metrics.length === 0 && <p className="muted">No metrics in this result.</p>}
      <ol className="metric-list">
        {orderMetrics(ev.metrics).map((m) => {
          const target = formatTarget(m);
          const base = formatBaseline(m);
          return (
            <li key={m.name} data-testid="metric-row" data-met={String(m.met)}>
              <span className="metric-label">{m.label}</span>:{" "}
              <strong data-testid="metric-value">{formatMetricValue(m.unit, m.value)}</strong>
              {target && <span> · target {target}</span>}
              {base && <span> · baseline {base}</span>}{" "}
              {m.met === true && <span className="met-ok">✓ met</span>}
              {m.met === false && <span className="met-bad">✗ not met</span>}
              {m.met === null && <span className="muted">no target</span>}
            </li>
          );
        })}
      </ol>
      {(ev.notes ?? []).map((n, i) => (
        <p key={i} className="notice" data-testid="eval-note">
          {n}
        </p>
      ))}
    </article>
  );
}

export function AccuracyTab() {
  const q = useQuery({ queryKey: ["accuracy"], queryFn: fetchAccuracy, retry: false });
  return (
    <section className="accuracy" data-testid="accuracy-tab" aria-label="Accuracy">
      <h2>Accuracy</h2>
      {q.isPending && <p className="muted">Loading accuracy…</p>}
      {q.isError && (
        <p className="err" role="alert" data-testid="accuracy-error">
          Accuracy results unavailable.
        </p>
      )}
      {q.data && q.data.evals.length === 0 && (
        <p className="muted" data-testid="accuracy-empty">
          No eval results yet. Run the evals to fill this tab.
        </p>
      )}
      {q.data?.evals.map((ev) => <EvalCard key={ev.id} ev={ev} />)}
    </section>
  );
}
