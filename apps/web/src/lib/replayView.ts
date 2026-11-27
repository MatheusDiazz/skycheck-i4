import type { ReplayState } from "../api";
import { formatLocalTime, formatUtcTime } from "./feedAge";

export const MAX_SPEED = 10;
export const MIN_SPEED = 1;

export function clampSpeed(n: number): number {
  if (!Number.isFinite(n)) return MIN_SPEED;
  return Math.min(MAX_SPEED, Math.max(MIN_SPEED, Math.round(n)));
}

/** Badge text, or null in live mode. */
export function replayBadgeText(state: ReplayState | undefined): string | null {
  if (!state || state.mode !== "replay") return null;
  return `REPLAY ${state.date ?? "unknown date"} · ${state.speed}×`;
}

/** The replayed clock now: server time at fetch plus elapsed wall time times speed. */
export function replayNowIso(state: ReplayState, fetchedAtMs: number, nowMs: number): string {
  const elapsed = Math.max(0, nowMs - fetchedAtMs);
  return new Date(Date.parse(state.now) + elapsed * state.speed).toISOString();
}

export function replayClockText(iso: string): string {
  return `${formatLocalTime(iso)} · ${formatUtcTime(iso)}`;
}
