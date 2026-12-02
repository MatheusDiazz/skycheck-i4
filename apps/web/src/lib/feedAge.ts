import type { FeedName, FeedStatus } from "../api";
import { FRESHNESS_DATA_MAX_AGE_MS, maxAgeSeconds } from "./feedThresholds";

/** Every feed the top bar must account for. A feed that is not reported is "no data" (red). */
export const FEED_ORDER: FeedName[] = ["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"];

export type ChipState = "ok" | "stale" | "nodata";

export interface FeedChip {
  feed: FeedName;
  label: string;
  state: ChipState;
  /** Red whenever the state is not "ok". Unknown is never neutral. */
  red: boolean;
  text: string;
  ageMin: number | null;
  lastSuccessAt: string | null;
  error: string | null;
}

export function formatAge(ageSeconds: number): string {
  const min = Math.max(0, Math.floor(ageSeconds / 60));
  if (min < 1) return "<1 min old";
  if (min < 120) return `${min} min old`;
  return `${Math.floor(min / 60)} h old`;
}

/** Local (America/New_York) clock time, e.g. "2:05 PM EST". */
export function formatLocalTime(iso: string): string {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(new Date(iso));
}

/** Local date and time, e.g. "Jun 18, 2:56 PM EDT". */
export function formatLocalDateTime(iso: string): string {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(new Date(iso));
}

export function formatUtcTime(iso: string): string {
  return `${new Date(iso).toISOString().slice(11, 16)}Z`;
}

export type FreshnessInput =
  | {
      kind: "data";
      feeds: FeedStatus[];
      /** Wall time when the freshness answer arrived (hung-refetch safety net). */
      fetchedAtMs: number;
      /** The data clock (replay time) at fetchedAtMs and its speed. Default: wall clock, 1x. */
      clock?: { atFetchMs: number; speed: number };
    }
  | { kind: "error" }; // 503, network error, or any failed request

/**
 * Pure decision: one chip per feed. The age is the data clock (replay time in
 * replay mode) minus the feed's own last_success_at, never the server's age_s
 * (which is wall-based and wrong under replay). "stale" is the server's flag. Failed request, missing feed, ok=false, stale=true or an
 * unknown age are all red.
 */
export function buildChips(input: FreshnessInput, nowMs: number): FeedChip[] {
  return FEED_ORDER.map((feed): FeedChip => {
    const label = feed.toUpperCase();
    const nodata = (error: string | null): FeedChip => ({
      feed,
      label,
      state: "nodata",
      red: true,
      text: `${label} no data`,
      ageMin: null,
      lastSuccessAt: null,
      error,
    });
    if (input.kind === "error") return nodata("freshness unavailable");
    const s = input.feeds.find((f) => f.feed === feed);
    const last = s?.last_success_at ? Date.parse(s.last_success_at) : NaN;
    if (!s || Number.isNaN(last)) return nodata(s?.error ?? "no data reported");
    const wallElapsed = Math.max(0, nowMs - input.fetchedAtMs);
    const clock = input.clock ?? { atFetchMs: input.fetchedAtMs, speed: 1 };
    const dataNow = clock.atFetchMs + wallElapsed * clock.speed;
    const ageS = Math.max(0, (dataNow - last) / 1000);
    const dataTooOld = wallElapsed > FRESHNESS_DATA_MAX_AGE_MS;
    // Only traffic has a client-side limit (its server limit is fixed); other feeds
    // follow the server's per-feed `stale` flag.
    const bad = s.stale || !s.ok || (feed === "traffic" && ageS > maxAgeSeconds(feed)) || dataTooOld;
    return {
      feed,
      label,
      state: bad ? "stale" : "ok",
      red: bad,
      text: `${label} ${formatAge(ageS)}${bad ? " (stale)" : ""}`,
      ageMin: Math.floor(ageS / 60),
      lastSuccessAt: s.last_success_at,
      error: s.error ?? null,
    };
  });
}

/** The bar indicator is red when any chip is red. */
export const anyRed = (chips: FeedChip[]): boolean => chips.some((c) => c.red);
