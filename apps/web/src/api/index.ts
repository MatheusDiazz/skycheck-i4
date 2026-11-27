import type { components } from "./types";
import { API_TIMEOUT_MS } from "../lib/feedThresholds";

type S = components["schemas"];

export type Alert = S["Alert"];
export type AlternativeChoice = S["AlternativeChoice"];
export type Briefing = S["Briefing"];
export type BriefingSentence = S["BriefingSentence"];
export type Decision = S["Decision"];
export type DecisionRequest = components["schemas"]["DecisionRequest"];
export type DecisionSnapshot = components["schemas"]["DecisionSnapshot"];
export type Fact = S["Fact"];
export type FeedStatus = S["FeedStatus"];
export type Flight = S["Flight"];
export type FlightDetail = S["FlightDetail"];
export type FlightSegmentTiming = S["FlightSegmentTiming"];
export type Health = S["Health"];
export type PirepExtraction = S["PirepExtraction"];
export type PredictedPoint = S["PredictedPoint"];
export type RuleHit = S["RuleHit"];
export type SegmentStatus = S["SegmentStatus"];
export type TrackPoint = S["TrackPoint"];
export type TrafficTrack = S["TrafficTrack"];

export type CycleResult = S["CycleResult"];
export type StationObs = S["StationObs"];
export type SegmentInfo = S["SegmentInfo"];
export type FeedName = FeedStatus["feed"];

/** Always relative: Vite proxies in dev, Firebase rewrites in production. */
export const API_BASE = "/api";

/** Thrown for any non-2xx answer so callers can tell a 503 (no cycle yet) from a network error. */
export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, { signal: AbortSignal.timeout(API_TIMEOUT_MS) });
  if (!res.ok) throw new ApiError(res.status, `${path}: HTTP ${res.status}`);
  return (await res.json()) as T;
}

export const fetchFreshness = () => getJson<FeedStatus[]>("/freshness");
export const fetchCorridor = () => getJson<CycleResult>("/corridor");

export type RawRecord = S["RawRecordOut"];
export type Color = SegmentStatus["color"];
export const fetchRaw = (ref: string) => getJson<RawRecord>(`/raw/${encodeURIComponent(ref)}`);

export type LayerName = "corridor" | "entry_exit" | "airspace" | "troutes";
export const fetchLayer = (name: LayerName) => getJson<GeoJSON.FeatureCollection>(`/layers/${name}`);

export async function fetchHealth(): Promise<Health> {
  const res = await fetch(`${API_BASE}/health`, { signal: AbortSignal.timeout(API_TIMEOUT_MS) });
  if (!res.ok) throw new Error(`health: HTTP ${res.status}`);
  return (await res.json()) as Health;
}

export async function fetchFlights(): Promise<FlightDetail[]> {
  const data = await getJson<unknown>("/flights");
  if (!Array.isArray(data)) throw new ApiError(502, "/flights: not a list");
  return data as FlightDetail[];
}
