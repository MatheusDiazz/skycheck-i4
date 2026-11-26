import type { FeedName } from "../api";

/**
 * Client-side mirror of the server's freshness limits, used only as a
 * safety net so a hung refetch can never leave a chip looking fresh. The
 * server stays the authority (its `stale` flag still turns a chip red).
 * Keep in sync with services/api/skycheck/core/thresholds.py:
 * TRAFFIC_MAX_AGE (300 s) and FEED_FETCH_MAX_AGE (15 min).
 */
export const TRAFFIC_MAX_AGE_S = 300;
export const FEED_FETCH_MAX_AGE_S = 15 * 60;

export const maxAgeSeconds = (feed: FeedName): number =>
  feed === "traffic" ? TRAFFIC_MAX_AGE_S : FEED_FETCH_MAX_AGE_S;

export const FRESHNESS_REFETCH_MS = 60_000;
/** If the freshness data itself is older than this, every chip is red. */
export const FRESHNESS_DATA_MAX_AGE_MS = 2 * FRESHNESS_REFETCH_MS;

export const API_TIMEOUT_MS = 10_000;
