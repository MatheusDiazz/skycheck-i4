import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useCycle } from "./useCycle";
import { useFlights } from "./useFlights";

const cycleBody = { statuses: [{ segment_id: "LAL-TPA", color: "green" }], segments: [], facts: [] };
const flightsBody = [
  {
    flight: { id: "SIM-1", sim: true, status: "green", route_id: "ORL-TPA", timings: [] },
    statuses_at_eta: [{ segment_id: "LAL-TPA", color: "green" }],
  },
];

function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
}

const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body });
const route = (fail: () => boolean) =>
  vi.fn(async (url: string) => {
    if (fail()) throw new Error("down");
    return ok(String(url).includes("flights") ? flightsBody : cycleBody);
  });

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("stale cycle / lost connection", () => {
  it("fresh data keeps normal colors", async () => {
    vi.stubGlobal("fetch", route(() => false));
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ c: useCycle(), f: useFlights() }), { wrapper });
    await waitFor(() => expect(result.current.c.data).toBeDefined());
    await waitFor(() => expect(result.current.f.data).toBeDefined());
    expect(result.current.c.lost).toBe(false);
    expect(result.current.f.data?.[0]?.flight.status).toBe("green");
  });

  it("good fetch then failure makes everything red NO DATA", async () => {
    let failing = false;
    vi.stubGlobal("fetch", route(() => failing));
    const { client, wrapper } = setup();
    const { result } = renderHook(() => ({ c: useCycle(), f: useFlights() }), { wrapper });
    await waitFor(() => expect(result.current.c.data).toBeDefined());
    await waitFor(() => expect(result.current.f.data?.[0]?.flight.status).toBe("green"));
    failing = true;
    await act(async () => {
      await client.refetchQueries();
    });
    await waitFor(() => expect(result.current.c.lost).toBe(true));
    expect(result.current.c.data).toBeUndefined();
    expect(result.current.f.lost).toBe(true);
    expect(result.current.f.data?.[0]?.flight.status).toBe("red");
    expect(result.current.f.data?.[0]?.statuses_at_eta).toEqual([]);
  });

  it("data older than the max age turns red without a new fetch", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.stubGlobal("fetch", route(() => false));
    const { client, wrapper } = setup();
    const { result, rerender } = renderHook(() => ({ c: useCycle(), f: useFlights() }), { wrapper });
    await waitFor(() => expect(result.current.c.data).toBeDefined());
    await waitFor(() => expect(result.current.f.data).toBeDefined());
    await client.cancelQueries();
    vi.setSystemTime(Date.now() + 16 * 60_000);
    rerender();
    expect(result.current.c.lost).toBe(true);
    expect(result.current.c.data).toBeUndefined();
    expect(result.current.f.data?.[0]?.flight.status).toBe("red");
  });
});
