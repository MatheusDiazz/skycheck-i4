import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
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

const renderQueue = (flights: FlightDetail[], lost = false) =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <FlightQueue flights={flights} error={false} lost={lost} />
    </QueryClientProvider>,
  );

/** The data clock is the replay clock; mock the replay endpoint to 2026-07-01T19:00:00Z. */
const stubReplayNow = (now = "2026-07-01T19:00:00Z") =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ mode: "replay", date: "2026-07-01", now, speed: 1, available_dates: [] }),
    })),
  );

afterEach(() => vi.unstubAllGlobals());

describe("FlightQueue lost connection", () => {
  it("shows NO DATA on every card", () => {
    renderQueue([mk("SIM-101", "2026-07-01T18:00:00Z")], true);
    expect(screen.getByTestId("flight-chip")).toHaveTextContent("NO DATA");
  });
});

describe("FlightQueue", () => {
  it("renders SIM tag, chip text, local time and selects on click", async () => {
    const flights = [mk("SIM-102", "2026-07-01T20:00:00Z"), mk("SIM-101", "2026-07-01T18:00:00Z")];
    renderQueue(flights);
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
    expect(screen.getByText(/Route status at arrival times/)).toBeInTheDocument();
    const rows = screen.getAllByTestId("eta-row");
    expect(rows[0]).toHaveTextContent("CAUTION");
    expect(rows[1]).toHaveTextContent("NO DATA");
  });
});

describe("FlightCard approved alternative and passed departures", () => {
  const withAlt = (state: string) => {
    const d = mk("SIM-101", "2026-07-01T20:00:00Z", state);
    d.flight.approved_alternative = {
      departure_at: "2026-07-01T19:45:00Z",
      destination: "TPA",
      route_id: "ORL-TPA",
      status: "yellow",
      decision_id: "d1",
      timings: [],
      segment_colors: {},
    } as never;
    return d;
  };
  it("route label uses the alternative's destination", () => {
    renderQueue([withAlt("approved")]);
    expect(screen.getByTestId("flight-card")).toHaveTextContent("TPA → TPA");
    expect(screen.getByTestId("flight-card")).not.toHaveTextContent("TPA → ORL");
  });
  it("shows airborne / landed on the alternative", () => {
    renderQueue([withAlt("airborne")]);
    expect(screen.getByTestId("approved-alt")).toHaveTextContent("airborne on alternative 19:45Z");
    expect(screen.getByTestId("approved-alt")).toHaveTextContent("to TPA");
  });
  it("shows landed on the alternative", () => {
    renderQueue([withAlt("landed")]);
    expect(screen.getByTestId("approved-alt")).toHaveTextContent("landed on alternative 19:45Z");
  });
  it("an undecided flight past departure shows 'departure passed' instead of its color", async () => {
    stubReplayNow("2026-07-01T19:00:00Z");
    renderQueue([mk("SIM-101", "2026-07-01T18:00:00Z"), mk("SIM-102", "2026-07-01T20:00:00Z")]);
    const chips = await screen.findAllByTestId("flight-chip");
    await vi.waitFor(() => expect(screen.getAllByTestId("flight-chip")[0]).toHaveTextContent("departure passed – not flown"));
    expect(chips).toHaveLength(2);
    expect(screen.getAllByTestId("flight-chip")[1]).toHaveTextContent("CAUTION");
  });
  it("an approved flight is not marked as not flown", async () => {
    stubReplayNow("2026-07-01T23:00:00Z");
    renderQueue([mk("SIM-101", "2026-07-01T18:00:00Z", "approved")]);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.getByTestId("flight-chip")).not.toHaveTextContent("departure passed");
  });
});
