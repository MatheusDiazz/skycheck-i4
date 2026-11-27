import type { Color, FlightDetail } from "../api";
import { FEED_FETCH_MAX_AGE_S } from "./feedThresholds";

/** Re-evaluate staleness this often so time-based expiry needs no new fetch. */
export const LIVENESS_TICK_MS = 30_000;

/**
 * Data is usable only if present, the last fetch did not fail, and it is not
 * older than the feed-fetch max age (mirrors core/thresholds.py
 * FEED_FETCH_MAX_AGE via feedThresholds.ts). Otherwise the views show red
 * NO DATA (AGENTS.md rule 2: unknown is red).
 */
export function isUsable(args: {
  hasData: boolean;
  isError: boolean;
  dataUpdatedAt: number;
  nowMs: number;
  maxAgeS?: number;
}): boolean {
  const { hasData, isError, dataUpdatedAt, nowMs, maxAgeS = FEED_FETCH_MAX_AGE_S } = args;
  if (!hasData || isError || !dataUpdatedAt) return false;
  return nowMs - dataUpdatedAt <= maxAgeS * 1000;
}

/** Flights when the connection is lost: every status red, no per-ETA statuses (rendered NO DATA). */
export function maskFlights(flights: FlightDetail[] | undefined, usable: boolean): FlightDetail[] | undefined {
  if (usable || !flights) return flights;
  const red: Color = "red";
  return flights.map((d) => ({ ...d, flight: { ...d.flight, status: red }, statuses_at_eta: [] }));
}

export const LOST_MESSAGE = "Connection to SkyCheck lost — showing NO DATA";
