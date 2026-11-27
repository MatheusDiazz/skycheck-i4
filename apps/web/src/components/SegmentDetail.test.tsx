import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { CycleResult } from "../api";
import { SegmentDetail } from "./SegmentDetail";

const cycle = {
  cycle_id: "c1",
  feeds: [],
  segments: [{ segment_id: "LAL-STX", stations: ["KLAL", "KGIF", "KBOW"], borrowed_station: true }],
  stations: [
    { icao: "KLAL", missing: false, age_s: 600, visibility_mi: 2, ceiling_ft: 900, present_weather: ["BR"], sky_reported: true },
    { icao: "KGIF", missing: true, sky_reported: false },
  ],
  facts: [{ id: "F1", raw_ref: "metar:KLAL", kind: "metar", text: "t", values: {}, source: "s", observed_at: "2026-01-01T17:00:00Z", sim: false }],
  statuses: [
    {
      segment_id: "LAL-STX",
      color: "red",
      weather_color: "red",
      traffic_color: "green",
      borrowed_station: true,
      stations: ["KLAL", "KGIF", "KBOW"],
      missing_stations: ["KGIF"],
      p_below_limits: null,
      valid_at: "2026-01-01T17:00:00Z",
      hits: [
        {
          rule_id: "VIS_LT_3",
          color: "red",
          message: "visibility 2 mi, minimum 3 mi",
          observed: 2,
          threshold: 3,
          threshold_source: "FAA VFR/MVFR – CONFIRM",
          fact_ids: ["F1"],
        },
      ],
    },
  ],
} as unknown as CycleResult;

afterEach(() => vi.unstubAllGlobals());

function renderDetail(id: string, c: CycleResult | undefined = cycle) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SegmentDetail segmentId={id} cycle={c} fetchedAtMs={Date.now()} onClose={() => {}} />
    </QueryClientProvider>,
  );
}

describe("SegmentDetail", () => {
  it("shows rules, source badge, stations, borrowed flag and no-forecast note", () => {
    renderDetail("LAL-STX");
    expect(screen.getByTestId("segment-chip")).toHaveTextContent("NO-GO");
    expect(screen.getByTestId("hits")).toHaveTextContent("visibility 2 mi, minimum 3 mi");
    expect(screen.getByTestId("hits")).toHaveTextContent("FAA VFR/MVFR – CONFIRM");
    expect(screen.getByTestId("hits")).toHaveTextContent("unconfirmed");
    expect(screen.getByTestId("borrowed-flag")).toHaveTextContent(
      "Borrows KLAL, KGIF, KBOW — no station at SunTrax",
    );
    expect(screen.getByTestId("no-forecast")).toHaveTextContent("No forecast model yet");
    const stations = screen.getByTestId("stations");
    expect(stations).toHaveTextContent("10 min old");
    expect(stations).toHaveTextContent("vis 2 mi");
    expect(stations).toHaveTextContent("ceiling 900 ft");
    expect(stations.querySelector('[data-missing="true"]')).toHaveTextContent("KGIF");
    expect(stations.querySelector('[data-missing="true"]')).toHaveTextContent("missing");
  });

  it("segment without status is red no data", () => {
    renderDetail("ISM-MCO");
    expect(screen.getByTestId("segment-chip")).toHaveTextContent("NO DATA");
    expect(screen.getByTestId("segment-chip")).toHaveClass("color-red");
  });

  it("fetches the raw report on click", async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ref: "metar:KLAL", feed: "metar", observed_at: "x", payload: "KLAL 011700Z 00000KT 2SM", sim: false }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    renderDetail("LAL-STX");
    await userEvent.click(screen.getByRole("button", { name: /raw metar:KLAL/ }));
    expect(await screen.findByTestId("raw-payload")).toHaveTextContent("KLAL 011700Z");
    expect(fetchMock).toHaveBeenCalledWith("/api/raw/metar%3AKLAL", expect.anything());
  });
});
