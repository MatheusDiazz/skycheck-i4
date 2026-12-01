import type { FeedName, FeedStatus } from "../api";
import { FRESHNESS_DATA_MAX_AGE_MS, effectiveMaxAgeSeconds } from "./feedThresholds";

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
  /** The limit with its source, as sent by the server (rule 9), e.g. "6 min". */
  limitText: string | null;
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

export function formatUtcTime(iso: string): string {
  return `${new Date(iso).toISOString().slice(11, 16)}Z`;
}

export type FreshnessInput =
  | { kind: "data"; feeds: FeedStatus[]; fetchedAtMs: number }
  | { kind: "error" }; // 503, network error, or any failed request

/**
 * Pure decision: one chip per feed. The age ticks locally from the moment the
 * data was fetched. Failed request, missing feed, ok=false, stale=true or an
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
      limitText: null,
    });
    if (input.kind === "error") return nodata("freshness unavailable");
    const s = input.feeds.find((f) => f.feed === feed);
    if (!s || s.age_s === null) return nodata(s?.error ?? "no data reported");
    const ageS = s.age_s + Math.max(0, (nowMs - input.fetchedAtMs) / 1000);
    const dataTooOld = nowMs - input.fetchedAtMs > FRESHNESS_DATA_MAX_AGE_MS;
    const bad = s.stale || !s.ok || ageS > effectiveMaxAgeSeconds(feed, s.max_age_s) || dataTooOld;
    return {
      feed,
      label,
      state: bad ? "stale" : "ok",
      red: bad,
      text: `${label} ${formatAge(ageS)}${bad ? " (stale)" : ""}`,
      ageMin: Math.floor(ageS / 60),
      lastSuccessAt: s.last_success_at,
      error: s.error ?? null,
      limitText: s.limit_text ?? null,
    };
  });
}

/** The bar indicator is red when any chip is red. */
export const anyRed = (chips: FeedChip[]): boolean => chips.some((c) => c.red);
