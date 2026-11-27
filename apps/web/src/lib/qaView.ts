import type { AlternativeChoice, AlternativeOption, Answer } from "../api";

export const QUESTION_MAX = 500;
export const QA_LABEL = "Answers use only current facts and code-computed what-ifs";

/** Choosing an option only pre-fills this; it never submits a decision (rule 6). */
export function optionToChoice(o: AlternativeOption): AlternativeChoice {
  return { departure_at: o.departure_at, destination: o.destination };
}

export const canAsk = (q: string): boolean => q.trim().length > 0 && q.length <= QUESTION_MAX;

/** Rule 4: a fallback answer shows the fact list and the reason, never the sentences. */
export function answerView(a: Answer): { mode: "sentences" | "facts"; reasonText: string | null } {
  if (a.fallback) {
    return { mode: "facts", reasonText: `answer could not be verified: ${a.fallback_reason ?? "unknown reason"}` };
  }
  return { mode: "sentences", reasonText: null };
}

/** Code-made notice that a requested what-if could not be computed; shown whether or not a sentence cites it. */
export function whatIfNotComputed(facts: { id: string; text: string }[]): string[] {
  return facts.filter((f) => f.id.endsWith("-WHATIF-NOT-COMPUTED")).map((f) => f.text);
}
