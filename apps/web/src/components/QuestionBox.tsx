import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import type { Answer, Fact } from "../api";
import { errorDetail } from "../api/m4";
import { postQuestion } from "../api/m9";
import { factMap } from "../lib/decisionView";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";
import { formatLocalTime, formatUtcTime } from "../lib/feedAge";
import { QA_LABEL, QUESTION_MAX, answerView, canAsk, whatIfNotComputed } from "../lib/qaView";
import { FactListView, SentenceList } from "./BriefingPanel";

export function AnswerView({ answer, extraFacts }: { answer: Answer; extraFacts?: Fact[] }) {
  const v = answerView(answer);
  const facts = factMap(answer.facts, extraFacts);
  const w = answer.what_if;
  return (
    <div className="answer" data-testid="answer">
      <p className="muted">Q: {answer.question}</p>
      {whatIfNotComputed(answer.facts).map((t, i) => (
        <p key={i} className="notice" role="status" data-testid="whatif-not-computed">
          {t}
        </p>
      ))}
      {v.mode === "facts" ? (
        <>
          <p className="notice" role="alert" data-testid="answer-fallback">
            {v.reasonText}
          </p>
          <FactListView list={answer.facts} refIso={answer.generated_at} />
        </>
      ) : (
        <SentenceList sentences={answer.sentences} facts={facts} refIso={answer.generated_at} testId="answer-sentences" />
      )}
      {w && (
        <div className="what-if" data-testid="what-if">
          <strong>What if</strong>: depart {formatLocalTime(w.departure_at)} ({formatUtcTime(w.departure_at)}) to{" "}
          {w.destination}{" "}
          <span className={`color-chip color-${w.color}`}>
            <span aria-hidden="true">{COLOR_ICON[w.color]} </span>
            {COLOR_LABEL[w.color]}
          </span>
          <ul>
            {Object.entries(w.segment_colors).map(([seg, c]) => (
              <li key={seg}>
                {seg}{" "}
                <span className={`color-chip color-${c}`}>
                  <span aria-hidden="true">{COLOR_ICON[c]} </span>
                  {COLOR_LABEL[c]}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

export function QuestionBox({ flightId, extraFacts }: { flightId: string; extraFacts?: Fact[] }) {
  const [q, setQ] = useState("");
  const m = useMutation({ mutationFn: (text: string) => postQuestion(flightId, text.trim()) });
  return (
    <section className="question-box" data-testid="question-box" aria-label="Ask a question">
      <h3>Ask a question</h3>
      <p className="muted">{QA_LABEL}</p>
      <textarea
        value={q}
        maxLength={QUESTION_MAX}
        rows={2}
        aria-label="Question"
        data-testid="question-input"
        onChange={(e) => setQ(e.target.value)}
      />
      <div className="muted">
        {q.length}/{QUESTION_MAX}
      </div>
      <button type="button" disabled={!canAsk(q) || m.isPending} data-testid="question-submit" onClick={() => m.mutate(q)}>
        {m.isPending ? "Asking…" : "Ask"}
      </button>
      {m.isError && (
        <p className="err" role="alert" data-testid="question-error">
          Question failed: {errorDetail(m.error)}
        </p>
      )}
      {m.data && <AnswerView answer={m.data} extraFacts={extraFacts} />}
    </section>
  );
}
