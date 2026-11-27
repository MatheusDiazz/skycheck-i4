import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { Answer } from "../api";
import { AnswerView } from "./QuestionBox";

const fact = {
  id: "F-METAR-KLAL-1",
  kind: "metar" as const,
  text: "KLAL visibility 2 mi",
  values: { visibility_mi: 2 },
  source: "METAR KLAL",
  observed_at: "2026-06-18T17:48:00Z",
  sim: false,
};
const base: Answer = {
  facts: [fact],
  fallback: false,
  fallback_reason: null,
  flight_id: "SIM-1",
  generated_at: "2026-06-18T18:00:00Z",
  model: "mock",
  question: "Why red?",
  sentences: [{ text: "Visibility is 2 miles.", fact_ids: [fact.id] }],
  what_if: null,
};
const wrap = (a: Answer) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AnswerView answer={a} />
    </QueryClientProvider>,
  );

describe("AnswerView", () => {
  it("always shows a what-if-not-computed fact as a notice, even when uncited", () => {
    const nc = { ...fact, id: "F-Q-WHATIF-NOT-COMPUTED", kind: "rule" as const, text: "What-if not computed: out of range" };
    wrap({ ...base, facts: [fact, nc] });
    expect(screen.getByTestId("whatif-not-computed")).toHaveTextContent("What-if not computed: out of range");
    expect(screen.getByText("Visibility is 2 miles.")).toBeInTheDocument();
  });
  it("shows no notice when there is no such fact", () => {
    wrap(base);
    expect(screen.queryByTestId("whatif-not-computed")).toBeNull();
  });
  it("shows sentences with chips", () => {
    wrap(base);
    expect(screen.getByText("Visibility is 2 miles.")).toBeInTheDocument();
    expect(screen.getByTestId("fact-tag")).toHaveTextContent("METAR KLAL");
  });
  it("fallback shows the fact list and reason, never the sentences", () => {
    wrap({ ...base, fallback: true, fallback_reason: "number mismatch" });
    expect(screen.getByTestId("answer-fallback")).toHaveTextContent("answer could not be verified: number mismatch");
    expect(screen.queryByText("Visibility is 2 miles.")).toBeNull();
    expect(screen.getByTestId("fact-list")).toHaveTextContent("KLAL visibility 2 mi");
  });
  it("renders the what-if card", () => {
    wrap({
      ...base,
      what_if: {
        color: "green",
        departure_at: "2026-06-18T19:00:00Z",
        destination: "TIX",
        fact_ids: [],
        segment_colors: { "MCO-TIX": "green" },
      },
    });
    expect(screen.getByTestId("what-if")).toHaveTextContent("MCO-TIX");
  });
});
