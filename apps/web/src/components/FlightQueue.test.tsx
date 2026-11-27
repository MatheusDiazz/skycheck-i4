import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import type { FlightDetail } from "../api";
import { useUi } from "../store/ui";
import { FlightPanel } from "./FlightPanel";
import { FlightQueue } from "./FlightQueue";

const mk = (id: string, dep: string, state = "scheduled"): FlightDetail =>
  ({
    flight: {
      id,
      sim: true,
      route_id: "ORL-TPA",
      origin: "TPA",
      destination: "ORL",
      departure_at: dep,
      cruise_mph: 150,
      cruise_alt_ft: 2000,
      timings: [
        { segment_id: "LAL-TPA", enter_at: dep, exit_at: dep },
        { segment_id: "LAL-STX", enter_at: dep, exit_at: dep },
      ],
      status: "yellow",
      state,
    },
    statuses_at_eta: [{ segment_id: "LAL-TPA", color: "yellow", hits: [], valid_at: dep }],
  }) as unknown as FlightDetail;

describe("FlightQueue lost connection", () => {
  it("shows NO DATA on every card", () => {
    render(<FlightQueue flights={[mk("SIM-101", "2026-07-01T18:00:00Z")]} error={false} lost />);
    expect(screen.getByTestId("flight-chip")).toHaveTextContent("NO DATA");
  });
});

describe("FlightQueue", () => {
  it("renders SIM tag, chip text, local time and selects on click", async () => {
    const flights = [mk("SIM-102", "2026-07-01T20:00:00Z"), mk("SIM-101", "2026-07-01T18:00:00Z")];
    render(<FlightQueue flights={flights} error={false} />);
    const cards = screen.getAllByTestId("flight-card");
    expect(cards).toHaveLength(2);
    expect(cards[0]!).toHaveTextContent("SIM-101");
    expect(within(cards[0]!).getByTestId("sim-tag")).toHaveTextContent("SIM");
    expect(cards[0]!).toHaveTextContent("CAUTION");
    expect(cards[0]!).toHaveTextContent("2:00 PM EDT");
    await userEvent.click(within(cards[0]!).getByRole("button"));
    expect(useUi.getState().selectedFlight).toBe("SIM-101");
  });
});

describe("FlightPanel", () => {
  it("lists ETAs and shows NO DATA for a missing status", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FlightPanel detail={mk("SIM-101", "2026-07-01T18:00:00Z")} facts={[]} onClose={() => {}} />
      </QueryClientProvider>,
    );
    expect(screen.getByText(/at this flight's ETAs/)).toBeInTheDocument();
    const rows = screen.getAllByTestId("eta-row");
    expect(rows[0]).toHaveTextContent("CAUTION");
    expect(rows[1]).toHaveTextContent("NO DATA");
  });
});
