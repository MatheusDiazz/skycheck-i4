import {
  API_BASE,
  ApiError,
  type Alert,
  type BriefingView,
  type Decision,
  type DecisionRequest,
  type RosterUser,
  type SeenRequest,
} from "./index";
import { API_TIMEOUT_MS } from "../lib/feedThresholds";

// A briefing can wait on Gemini. Keep the client deadline within the hosting request budget.
const BRIEFING_TIMEOUT_MS = 55_000;

async function getJson<T>(path: string, timeoutMs = API_TIMEOUT_MS): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, { signal: AbortSignal.timeout(timeoutMs) });
  if (!res.ok) throw new ApiError(res.status, `${path}: HTTP ${res.status}`);
  return (await res.json()) as T;
}

async function sendJson<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(API_TIMEOUT_MS),
  });
  if (!res.ok) {
    let detail: unknown;
    try {
      detail = ((await res.json()) as { detail?: unknown }).detail;
    } catch {
      detail = undefined;
    }
    throw new ApiError(res.status, `${path}: HTTP ${res.status}`, detail);
  }
  return (await res.json()) as T;
}

export const fetchBriefing = (flightId: string) =>
  getJson<BriefingView>(`/flights/${encodeURIComponent(flightId)}/briefing`, BRIEFING_TIMEOUT_MS);
export const postDecision = (flightId: string, body: DecisionRequest) =>
  sendJson<Decision>(`/flights/${encodeURIComponent(flightId)}/decisions`, body);
async function getList<T>(path: string): Promise<T[]> {
  const data = await getJson<unknown>(path);
  if (!Array.isArray(data)) throw new ApiError(502, `${path}: not a list`);
  return data as T[];
}

export const fetchDecisions = () => getList<Decision>("/decisions");
export const fetchRoster = () => getList<RosterUser>("/roster");
export const fetchAlerts = () => getList<Alert>("/alerts");
export const postSeen = (alertId: string, body: SeenRequest) =>
  sendJson<Alert>(`/alerts/${encodeURIComponent(alertId)}/seen`, body);

/** True when the server rejected a decision with 409 (rule 7: refresh and ask again). */
export const isConflict = (e: unknown): boolean => e instanceof ApiError && e.status === 409;

/** The 409 reason code, or "" when the body carries none. */
export function conflictReason(e: unknown): string {
  if (!(e instanceof ApiError)) return "";
  const d = e.detail;
  if (typeof d === "string") return d;
  if (d && typeof d === "object" && typeof (d as { reason?: unknown }).reason === "string") {
    return (d as { reason: string }).reason;
  }
  return "";
}

export const COLOR_CHANGED_MESSAGE =
  "Conditions changed. Generate a new briefing before deciding.";

/** Human message for a 409 reason. Never a bare code. */
export function conflictMessage(reason: string): string {
  switch (reason) {
    case "color_changed":
      return COLOR_CHANGED_MESSAGE;
    case "stale_snapshot":
      return "A newer data cycle arrived. Generate a new briefing before deciding.";
    case "decided_since":
      return "Another decision was recorded for this flight. Generate a new briefing before deciding.";
    case "departure_passed":
      return "This flight's departure time has passed — it can no longer be approved or held here";
    case "action_not_allowed":
      return "That action isn't allowed at the current color. Generate a new briefing before deciding.";
    default:
      return `Generate a new briefing before deciding (${reason || "conflict"}).`;
  }
}

/** Human text for a server error detail (string, validation-error list, or object). */
export function errorDetail(e: unknown): string {
  if (!(e instanceof ApiError)) return e instanceof Error ? e.message : "Request failed";
  const d = e.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {
    return d
      .map((x) => (typeof x === "object" && x && "msg" in x ? String((x as { msg: unknown }).msg) : String(x)))
      .join("; ");
  }
  if (d && typeof d === "object") {
    const o = d as { message?: unknown; reason?: unknown };
    if (typeof o.message === "string") return o.message;
    if (typeof o.reason === "string") return o.reason;
  }
  return e.message;
}
