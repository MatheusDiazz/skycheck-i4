import type { components } from "./types";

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
export type FlightSegmentTiming = S["FlightSegmentTiming"];
export type Health = S["Health"];
export type PirepExtraction = S["PirepExtraction"];
export type PredictedPoint = S["PredictedPoint"];
export type RuleHit = S["RuleHit"];
export type SegmentStatus = S["SegmentStatus"];
export type TrackPoint = S["TrackPoint"];
export type TrafficTrack = S["TrafficTrack"];

/** Always relative: Vite proxies in dev, Firebase rewrites in production. */
export const API_BASE = "/api";

export async function fetchHealth(): Promise<Health> {
  const res = await fetch(`${API_BASE}/health`);
  if (!res.ok) throw new Error(`health: HTTP ${res.status}`);
  return (await res.json()) as Health;
}
