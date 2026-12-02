import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";

vi.mock("maplibre-gl", () => {
  class Map {
    keyboard = { disableRotation() {} };
    touchZoomRotate = { disableRotation() {} };
    getContainer() {
      return document.createElement("div");
    }
    addControl() {}
    on() {}
    remove() {}
  }
  class NavigationControl {}
  class LngLatBounds {
    extend() {}
  }
  return { Map, NavigationControl, LngLatBounds };
});

import { App } from "./App";
import { PROTOTYPE_BANNER_TEXT } from "./components/PrototypeBanner";

function renderApp() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <App />
    </QueryClientProvider>,
  );
}

const feed = (name: string, stale = false) => ({
  feed: name,
  ok: !stale,
  last_success_at: "2026-01-01T17:00:00Z",
  age_s: 240,
  stale,
  error: null,
});

afterEach(() => vi.unstubAllGlobals());

describe("App", () => {
  it("shows the prototype banner (no close control) and both attributions", () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({}) }));
    renderApp();
    expect(screen.getByRole("alert")).toHaveTextContent(PROTOTYPE_BANNER_TEXT);
    expect(screen.getByTestId("prototype-banner").querySelector("button")).toBeNull();
    expect(screen.getByText("Traffic: OpenSky Network")).toBeInTheDocument();
    expect(screen.getByText(/OpenFreeMap \/ OpenStreetMap contributors/)).toBeInTheDocument();
  });

  it("lists the 4 routes in the legend", () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({}) }));
    renderApp();
    const legend = screen.getByTestId("legend");
    for (const r of ["ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"]) expect(legend).toHaveTextContent(r);
  });

  it("shows ages and a fresh indicator when every feed is fresh", async () => {
    const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((f) => feed(f));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        url.endsWith("/freshness")
          ? { ok: true, status: 200, json: async () => feeds }
          : url.endsWith("/replay")
            ? {
                ok: true,
                status: 200,
                json: async () => ({ mode: "replay", date: "2026-01-01", now: "2026-01-01T17:04:00Z", speed: 1, available_dates: [] }),
              }
          : { ok: true, status: 200, json: async () => ({ type: "FeatureCollection", features: [] }) },
      ),
    );
    renderApp();
    expect(await screen.findByText(/METAR 4 min old/)).toBeInTheDocument();
    expect(screen.getByTestId("feed-indicator")).toHaveTextContent("Feeds fresh");
  });

  it("goes red when freshness returns 503", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({}) }));
    renderApp();
    expect(await screen.findByText("METAR no data")).toBeInTheDocument();
    expect(screen.getByTestId("feed-indicator")).toHaveTextContent("Data stale or missing");
  });
});
