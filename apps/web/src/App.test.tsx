import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { vi } from "vitest";

vi.mock("maplibre-gl", () => {
  class Map {
    addControl() {}
    remove() {}
  }
  class NavigationControl {}
  return { Map, NavigationControl };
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

const health = {
  status: "ok",
  role: "api",
  source: "live",
  now: "2026-01-01T00:00:00Z",
  prototype_notice: "x",
};

afterEach(() => vi.unstubAllGlobals());

describe("App", () => {
  it("shows the prototype banner and attribution footer", () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => health }));
    renderApp();
    expect(screen.getByRole("alert")).toHaveTextContent(PROTOTYPE_BANNER_TEXT);
    expect(screen.getByText("Traffic: OpenSky Network")).toBeInTheDocument();
  });

  it("shows API: ok when health succeeds", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => health }));
    renderApp();
    expect(await screen.findByText("API: ok")).toBeInTheDocument();
  });

  it("shows API: unreachable when health fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")));
    renderApp();
    expect(await screen.findByText("API: unreachable")).toBeInTheDocument();
  });
});
