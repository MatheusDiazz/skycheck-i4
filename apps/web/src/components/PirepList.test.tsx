import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import type { PirepView } from "../api";
import { PirepItems } from "./PirepList";

const base = { observed_at: "2026-06-18T18:00:00Z", reason: "r", sim: false };
const pireps: PirepView[] = [
  { ...base, id: "a", status: "applied", segment_ids: ["LAL-TPA"], raw_ref: "pirep:1", extraction: { hazard: "turbulence", severity: "moderate", altitude_ft: 2000, location_ident: "LAL", lat: 28, lon: -82, injection_suspected: false, confidence: 0.9 } },
  { ...base, id: "b", status: "flagged", segment_ids: [], extraction: null },
  { ...base, id: "c", status: "dropped", segment_ids: [], extraction: null },
  { ...base, id: "d", status: "ignored", segment_ids: [], extraction: null, reason: "<img src=x onerror=alert(1)>" },
];

describe("PirepItems", () => {
  it("renders a chip per status and never injects HTML", () => {
    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
        <PirepItems pireps={pireps} />
      </QueryClientProvider>,
    );
    const chips = screen.getAllByTestId("pirep-chip").map((c) => c.textContent);
    expect(chips[0]).toContain("raised LAL-TPA");
    expect(chips[1]).toContain("injection suspected");
    expect(chips[2]).toContain("reader output invalid");
    expect(chips[3]).toBe("ignored");
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<img src=x");
  });

  it("tags a staged PIREP with SIM and only that one", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PirepItems
          pireps={[
            { ...base, id: "s", status: "flagged", segment_ids: [], extraction: null, sim: true },
            { ...base, id: "t", status: "dropped", segment_ids: [], extraction: null },
          ]}
        />
      </QueryClientProvider>,
    );
    expect(screen.getAllByTestId("pirep-sim")).toHaveLength(1);
  });
});
