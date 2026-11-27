import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { vi } from "vitest";
import { useLayer } from "./useLayer";
import { useFreshness } from "./useFreshness";
import { ApiError } from "../api";

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    {children}
  </QueryClientProvider>
);

afterEach(() => vi.unstubAllGlobals());

describe("useLayer", () => {
  it("requests /api/layers/<name> and returns the GeoJSON", async () => {
    const fc = { type: "FeatureCollection", features: [] };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => fc });
    vi.stubGlobal("fetch", fetchMock);
    const { result } = renderHook(() => useLayer("entry_exit"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledWith("/api/layers/entry_exit", { signal: expect.any(AbortSignal) });
    expect(result.current.data).toEqual(fc);
  });

  it("surfaces an ApiError with the status on failure", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({}) }));
    const { result } = renderHook(() => useLayer("corridor"), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(ApiError);
    expect((result.current.error as ApiError).status).toBe(503);
  });
});

describe("fetch timeout", () => {
  it("passes AbortSignal.timeout(10 s) so a hung request fails", async () => {
    const spy = vi.spyOn(AbortSignal, "timeout");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) }));
    const { fetchFreshness } = await import("../api");
    await fetchFreshness();
    expect(spy).toHaveBeenCalledWith(10_000);
    spy.mockRestore();
  });
});

describe("useFreshness", () => {
  it("is all red while loading and after a network error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")));
    const { result } = renderHook(() => useFreshness(), { wrapper });
    expect(result.current.chips.every((c) => c.red)).toBe(true);
    await waitFor(() => expect(result.current.chips.every((c) => c.red)).toBe(true));
  });

  it("goes green when every feed is fresh (live clock)", async () => {
    const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((feed) => ({
      feed, ok: true, last_success_at: new Date(Date.now() - 60_000).toISOString(), age_s: 60, stale: false, error: null,
    }));
    const replay = { mode: "live", date: null, now: new Date().toISOString(), speed: 1, available_dates: [] };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(async (url: string) => ({
        ok: true, status: 200, json: async () => (url.includes("replay") ? replay : feeds),
      })),
    );
    const { result } = renderHook(() => useFreshness(), { wrapper });
    await waitFor(() => expect(result.current.chips.every((c) => !c.red)).toBe(true));
  });

  it("measures age on the replay clock, not the wall clock", async () => {
    const now = "2026-06-18T18:00:00Z";
    const feeds = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"].map((feed) => ({
      feed, ok: true, last_success_at: "2026-06-18T17:56:00Z", age_s: 5000, stale: false, error: null,
    }));
    const replay = { mode: "replay", date: "2026-06-18", now, speed: 1, available_dates: [] };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(async (url: string) => ({
        ok: true, status: 200, json: async () => (url.includes("replay") ? replay : feeds),
      })),
    );
    const { result } = renderHook(() => useFreshness(), { wrapper });
    await waitFor(() => expect(result.current.chips.every((c) => !c.red)).toBe(true));
    expect(result.current.chips[0]?.text).toMatch(/^METAR [45] min old$/);
  });
});
