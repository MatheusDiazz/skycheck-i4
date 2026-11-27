import type { CycleResult, Fact, SegmentStatus } from "../api";

export const HORIZONS = [0, 60, 120, 180] as const;
export type Horizon = (typeof HORIZONS)[number];

export function horizonName(offset: number): string {
  return offset === 0 ? "Now" : `+${offset / 60} h`;
}

/**
 * The cycle as seen at a slider offset: `statuses` come from the matching
 * horizon. A missing horizon yields no statuses, so every segment is red NO DATA
 * (never Now's colors; safety rule 2).
 */
export function cycleAtHorizon(cycle: CycleResult | undefined, offset: number): CycleResult | undefined {
  if (!cycle || offset === 0) return cycle;
  const h = cycle.horizons?.find((x) => x.offset_min === offset);
  return { ...cycle, statuses: h ? h.statuses : [] };
}

export function localTime(iso: string): string {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(new Date(iso));
}

/** Absolute time of the selected slider position, e.g. "+1 h · 2:30 PM EDT". */
export function horizonLabel(cycle: CycleResult | undefined, offset: number): string {
  const h = cycle?.horizons?.find((x) => x.offset_min === offset);
  const base = cycle?.valid_at;
  const iso =
    offset === 0 ? base : (h?.valid_at ?? (base ? new Date(Date.parse(base) + offset * 60_000).toISOString() : undefined));
  return `${horizonName(offset)} · ${iso ? localTime(iso) : "time unknown"}`;
}

function localClock(iso: string): string {
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    hour: "numeric",
    minute: "2-digit",
  }).format(new Date(iso));
}

/** Replace "HH:MMZ" in an API message with local time (date taken from the status' valid_at). */
export function localizeZulu(message: string, validAt: string): string {
  return message.replace(/\b(\d{2}):(\d{2})Z\b/g, (_m, hh: string, mm: string) => {
    const d = new Date(validAt);
    d.setUTCHours(Number(hh), Number(mm), 0, 0);
    if (d.getTime() < Date.parse(validAt) - 12 * 3600_000) d.setUTCDate(d.getUTCDate() + 1);
    return localClock(d.toISOString());
  });
}

/** Prediction sentence from the API's hit, else the probability; the UI never computes it. */
export function predictionText(status: SegmentStatus, facts: Fact[]): string {
  const hit = status.hits?.find((h) => h.rule_id === "P_BELOW_GT_30" || h.rule_id === "P_BELOW_GT_60");
  if (hit) return localizeZulu(hit.message, status.valid_at);
  const p = status.p_below_limits ?? null;
  if (p !== null) return `${Math.round(p * 100)}% chance of below-limits weather`;
  return facts.some((f) => f.kind === "prediction") ? "no forecast available" : "No forecast model yet";
}

export function replayLabel(cycle: CycleResult | undefined): string | null {
  if (!cycle || cycle.source !== "replay") return null;
  if (!cycle.replay_date) return "REPLAY";
  const d = new Date(`${cycle.replay_date}T12:00:00Z`);
  const s = new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", day: "numeric", month: "short", year: "numeric" }).format(d);
  return `REPLAY: weather of ${s}`;
}
