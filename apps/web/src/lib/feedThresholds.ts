import type { FeedName } from "../api";

/**
 * Client-side mirror of the server's freshness limits, used only as a
 * safety net so a hung refetch can never leave a chip looking fresh. The
 * server stays the authority (its `stale` flag still turns a chip red).
 * Keep in sync with services/api/skycheck/core/thresholds.py:
 * TRAFFIC_MAX_AGE (360 s), REPLAY_TRAFFIC_ALLOWANCE (216 s, ADR 0006) and
 * FEED_FETCH_MAX_AGE (15 min).
 */
export const TRAFFIC_MAX_AGE_S = 360;
export const REPLAY_TRAFFIC_ALLOWANCE_S = 216;
export const FEED_FETCH_MAX_AGE_S = 15 * 60;

/** Strict (live) limit: used when the server sends no usable `max_age_s`. */
export const maxAgeSeconds = (feed: FeedName): number =>
  feed === "traffic" ? TRAFFIC_MAX_AGE_S : FEED_FETCH_MAX_AGE_S;

/** Ceiling: the server's `max_age_s` is never trusted above this (replay traffic = 576 s). */
export const maxAllowedAgeSeconds = (feed: FeedName): number =>
  feed === "traffic" ? TRAFFIC_MAX_AGE_S + REPLAY_TRAFFIC_ALLOWANCE_S : FEED_FETCH_MAX_AGE_S;

/**
 * The limit a chip is judged with: the server's per-result `max_age_s` (so the bar agrees
 * with the map, ADR 0006), clamped to the ceiling. A missing, non-finite or non-positive
 * value falls back to the strict live limit.
 */
export function effectiveMaxAgeSeconds(feed: FeedName, serverMaxAgeS: number | null | undefined): number {
  if (typeof serverMaxAgeS !== "number" || !Number.isFinite(serverMaxAgeS) || serverMaxAgeS <= 0) {
    return maxAgeSeconds(feed);
  }
  return Math.min(serverMaxAgeS, maxAllowedAgeSeconds(feed));
}

export const FRESHNESS_REFETCH_MS = 60_000;
/** If the freshness data itself is older than this, every chip is red. */
export const FRESHNESS_DATA_MAX_AGE_MS = 2 * FRESHNESS_REFETCH_MS;

export const API_TIMEOUT_MS = 10_000;
