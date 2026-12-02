import { useState } from "react";
import type { BriefingView, Fact } from "../api";
import { ThresholdSource } from "./ThresholdSource";
import { useRaw } from "../hooks/useCycle";
import { factMap, newestFactAge, tagLabel } from "../lib/decisionView";
import { formatAge, formatLocalTime } from "../lib/feedAge";

function FactDetail({ fact, refIso }: { fact: Fact; refIso: string }) {
  const q = useRaw(fact.raw_ref ?? null);
  return (
    <div className="fact-detail" data-testid="fact-detail">
      <p>
        <strong>{fact.text}</strong>
        {fact.sim && <span className="sim-tag">SIM</span>}
      </p>
      <p className="muted">
        Source: <ThresholdSource source={fact.source} /> · observed {formatLocalTime(fact.observed_at)} (
        {formatAge((Date.parse(refIso) - Date.parse(fact.observed_at)) / 1000)})
      </p>
      {Object.keys(fact.values).length > 0 && (
        <ul className="fact-values">
          {Object.entries(fact.values).map(([k, v]) => (
            <li key={k}>
              {k}: {String(v)}
            </li>
          ))}
        </ul>
      )}
      {fact.raw_ref && q.isPending && <p className="muted">loading raw record…</p>}
      {fact.raw_ref && q.isError && <p className="err">raw record unavailable</p>}
      {q.data && <pre data-testid="raw-payload">{q.data.payload}</pre>}
    </div>
  );
}

function FactTag({
  id,
  fact,
  open,
  onToggle,
}: {
  id: string;
  fact: Fact | undefined;
  open: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      className={`fact-tag${fact ? "" : " fact-tag-unknown"}`}
      aria-expanded={open}
      title={fact ? fact.source : "unknown fact id"}
      data-testid="fact-tag"
      onClick={onToggle}
    >
      {tagLabel(id, fact)}
    </button>
  );
}

/** Plain fact list with source tags (used for fallbacks in briefing and answers). */
export function FactListView({ list, refIso }: { list: Fact[]; refIso: string }) {
  const [openId, setOpenId] = useState<string | null>(null);
  return (
    <ul className="fact-list" data-testid="fact-list">
      {list.map((f) => (
        <li key={f.id}>
          {f.text} {f.sim && <span className="sim-tag">SIM</span>}{" "}
          <FactTag id={f.id} fact={f} open={openId === f.id} onToggle={() => setOpenId((c) => (c === f.id ? null : f.id))} />
          <span className="muted"> {formatAge((Date.parse(refIso) - Date.parse(f.observed_at)) / 1000)}</span>
          {openId === f.id && <FactDetail fact={f} refIso={refIso} />}
        </li>
      ))}
    </ul>
  );
}

/** Sentences with fact-id chips and data age; clicking a chip opens the fact and its raw record. */
export function SentenceList({
  sentences,
  facts,
  refIso,
  testId = "sentences",
}: {
  sentences: { text: string; fact_ids: string[] }[];
  facts: Map<string, Fact>;
  refIso: string;
  testId?: string;
}) {
  const [openId, setOpenId] = useState<string | null>(null);
  const toggle = (id: string) => setOpenId((cur) => (cur === id ? null : id));
  const openFact = openId ? facts.get(openId) : undefined;
  return (
    <>
      <ol className="sentences" data-testid={testId}>
        {sentences.map((s, i) => {
          const age = newestFactAge(s.fact_ids, facts, refIso);
          return (
            <li key={i} data-testid="sentence">
              <span>{s.text}</span>{" "}
              <span className="tags">
                {s.fact_ids.map((id) => (
                  <FactTag key={id} id={id} fact={facts.get(id)} open={openId === id} onToggle={() => toggle(id)} />
                ))}
              </span>
              <div className="muted" data-testid="sentence-age">
                {age ? `data ${age.text} (observed ${formatLocalTime(age.observedAt)})` : "data age unknown"}
              </div>
            </li>
          );
        })}
      </ol>
      {openFact && <FactDetail fact={openFact} refIso={refIso} />}
    </>
  );
}

export function BriefingPanel({
  view,
  pending,
  error,
  extraFacts,
}: {
  view: BriefingView | undefined;
  pending: boolean;
  error: boolean;
  extraFacts?: Fact[];
}) {
  if (pending) return <p className="muted" role="status">Loading briefing…</p>;
  if (error || !view) return <p className="err">Briefing unavailable. No actions can be offered.</p>;

  const snap = view.snapshot;
  const briefing = snap.briefing;
  const facts = factMap(briefing?.facts, snap.facts, extraFacts);
  const refIso = briefing?.generated_at ?? snap.valid_at;

  const factList = (list: Fact[]) => <FactListView list={list} refIso={refIso} />;

  return (
    <section className="briefing" data-testid="briefing" aria-label="Briefing">
      <h3>Briefing</h3>
      {briefing === null ? (
        <>
          <p className="notice" data-testid="briefing-missing">
            No briefing was generated. Showing raw facts.
          </p>
          {factList(snap.facts)}
        </>
      ) : briefing.fallback ? (
        <>
          <p className="notice" role="alert" data-testid="fallback-notice">
            Showing raw facts (briefing failed check: {briefing.fallback_reason ?? "unknown reason"})
          </p>
          {factList(briefing.facts.length > 0 ? briefing.facts : snap.facts)}
        </>
      ) : (
        <SentenceList sentences={briefing.sentences} facts={facts} refIso={refIso} />
      )}
      {briefing && (
        <p className="muted" data-testid="briefing-model">
          {briefing.model === "mock" ? "mock" : `Gemini model: ${briefing.model}`} · generated{" "}
          {formatLocalTime(briefing.generated_at)} {briefing.sim && <span className="sim-tag">SIM</span>}
        </p>
      )}
    </section>
  );
}
