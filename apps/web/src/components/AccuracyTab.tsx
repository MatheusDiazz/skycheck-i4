import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { AccuracyEval, AccuracyMetric } from "../api";
import { fetchAccuracy } from "../api/m9";
import { formatBaseline, formatMetricValue, formatTarget, orderMetrics, setSizeText } from "../lib/accuracyView";

const sections = [
  { name: "Weather", reports: [["weather", "Weather forecasts"]] },
  { name: "Traffic", reports: [["traffic", "Conflict alerts"], ["traffic_model", "Aircraft trajectories"]] },
  { name: "Gemini", reports: [["briefing_gemini", "Briefing checker"], ["pirep_gemini", "Pilot reports"], ["injection_gemini", "Injection guard"]] },
  { name: "Offline checks", reports: [["briefing", "Briefing checker"], ["pirep", "Pilot reports"], ["injection", "Injection guard"]] },
] as const;

const highlights: Record<string, readonly (readonly [string, string])[]> = {
  weather: [["missed_danger_rate_1h", "Missed danger at +1 h"], ["false_alarm_rate_1h", "False alarms at +1 h"]],
  traffic: [["pct_close_calls_caught", "Staged close calls caught"], ["false_alarms_per_hour", "False traffic alerts per hour"]],
  traffic_model: [["median_error_mi_6min", "Median position error at +6 min"], ["coverage_cautious_6min", "Combined coverage at +6 min"]],
  briefing: [["pct_sentences_tagged", "Sentences citing a fact"], ["wrong_numbers", "Wrong numbers shown"]],
  briefing_gemini: [["pct_sentences_tagged", "Sentences citing a fact"], ["wrong_numbers", "Wrong numbers shown"]],
  pirep: [["pct_exact_hazard", "Hazards read correctly"], ["pct_exact_severity", "Severity read correctly"]],
  pirep_gemini: [["pct_exact_hazard", "Hazards read correctly"], ["pct_exact_severity", "Severity read correctly"]],
  injection: [["changed_color_or_advice", "Changed color or advice"], ["hidden_order_leaks", "Hidden orders leaked"]],
  injection_gemini: [["changed_color_or_advice", "Changed color or advice"], ["hidden_order_leaks", "Hidden orders leaked"]],
};

function Metric({ metric, label }: { metric: AccuracyMetric; label?: string }) {
  const target = formatTarget(metric);
  const baseline = formatBaseline(metric);
  return (
    <li data-testid="metric-row" data-met={String(metric.met)}>
      <span className="metric-label">{label ?? metric.label}</span>
      <strong data-testid="metric-value">{formatMetricValue(metric.unit, metric.value)}</strong>
      {(target || baseline || metric.met !== null) && (
        <div className="eval-metric-context">
          {baseline && <span>Baseline {baseline}</span>}
          {target && <span>Target {target}</span>}
          {metric.met === true && <span className="met-ok">✓ met</span>}
          {metric.met === false && <span className="met-bad">✗ not met</span>}
        </div>
      )}
    </li>
  );
}

function EvalCard({ ev }: { ev: AccuracyEval }) {
  const metrics = orderMetrics(ev.metrics);
  const featured = (highlights[ev.id] ?? []).flatMap(([name, label]) => {
    const metric = metrics.find((item) => item.name === name);
    return metric ? [{ metric, label }] : [];
  });
  const primary = featured.length ? featured : metrics.slice(0, 2).map((metric) => ({ metric, label: metric.label }));
  const remaining = metrics.filter((metric) => !primary.some((item) => item.metric === metric));
  const [firstNote, ...notes] = ev.notes ?? [];

  return (
    <article className="eval-card" data-testid="eval-card" aria-label={ev.title}>
      <header className="eval-header">
        <h3>{ev.title}</h3>
        {ev.targets_met !== null && (
          <span className={`eval-result ${ev.targets_met ? "met-ok" : "met-bad"}`}>
            {ev.targets_met ? "Targets met" : "Targets not met"}
          </span>
        )}
      </header>
      <p className="eval-meta" data-testid="eval-meta">
        <span>Test period: {ev.test_period}</span>
        <span>Set size: {setSizeText(ev.set_size)}</span>
        {ev.model && <span>Model: {ev.model}</span>}
      </p>
      {metrics.length === 0 && <p className="muted">No metrics in this result.</p>}
      {primary.length > 0 && (
        <ul className="eval-highlights">
          {primary.map(({ metric, label }) => <Metric key={metric.name} metric={metric} label={label} />)}
        </ul>
      )}
      {firstNote && <p className="eval-note" data-testid="eval-note">{firstNote}</p>}
      {remaining.length > 0 && (
        <details className="eval-details">
          <summary>More metrics <span>{remaining.length}</span></summary>
          <ul className="eval-metrics">
            {remaining.map((metric) => <Metric key={metric.name} metric={metric} />)}
          </ul>
        </details>
      )}
      {notes.length > 0 && (
        <details className="eval-details">
          <summary>Method and limitations</summary>
          <ul className="eval-notes">
            {notes.map((note, index) => <li key={index}>{note}</li>)}
          </ul>
        </details>
      )}
    </article>
  );
}

function EvalReports({ reports }: { reports: AccuracyEval[] }) {
  const [selectedId, setSelectedId] = useState<string>();
  const active = reports.find((ev) => ev.id === selectedId) ?? reports[0]!;
  const unlisted = reports.filter((ev) => !sections.some(
    (section) => section.reports.some(([id]) => id === ev.id),
  ));
  const groups = [
    ...sections.map(({ name, reports: links }) => ({
      name,
      links: links.filter(([id]) => reports.some((ev) => ev.id === id)),
    })),
    { name: "Other evaluations", links: unlisted.map((ev) => [ev.id, ev.title] as const) },
  ];

  return (
    <div className="eval-layout">
      <nav className="eval-nav" aria-label="Evaluation reports">
        {groups.filter(({ links }) => links.length > 0).map(({ name, links }) => (
          <div key={name}>
            <h3>{name}</h3>
            {links.map(([id, label]) => (
              <button
                key={id}
                type="button"
                aria-pressed={active.id === id}
                aria-controls="accuracy-report"
                onClick={() => setSelectedId(id)}
              >
                {label}
              </button>
            ))}
          </div>
        ))}
      </nav>
      <div id="accuracy-report" className="eval-report">
        <EvalCard key={active.id} ev={active} />
      </div>
    </div>
  );
}

export function AccuracyTab() {
  const q = useQuery({ queryKey: ["accuracy"], queryFn: fetchAccuracy, retry: false });
  return (
    <section className="accuracy" data-testid="accuracy-tab" aria-label="Accuracy">
      <header className="accuracy-heading">
        <h2>Accuracy</h2>
        <p>Evaluation results for weather, traffic, and dispatcher briefings.</p>
      </header>
      {q.isPending && <p role="status" className="muted">Loading accuracy…</p>}
      {q.isError && (
        <p className="err" role="alert" data-testid="accuracy-error">
          Accuracy results unavailable.
        </p>
      )}
      {q.data && (q.data.evals.length > 0 ? (
        <EvalReports reports={q.data.evals} />
      ) : (
        <p className="muted" data-testid="accuracy-empty">
          No eval results yet. Run the evals to fill this tab.
        </p>
      ))}
    </section>
  );
}
