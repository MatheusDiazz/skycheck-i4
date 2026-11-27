import {
  API_BASE,
  ApiError,
  type AccuracyReport,
  type Answer,
  type AlternativesResponse,
  type ReplayRequest,
  type ReplayState,
} from "./index";
import { API_TIMEOUT_MS } from "../lib/feedThresholds";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, { ...init, signal: AbortSignal.timeout(API_TIMEOUT_MS) });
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

const post = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });

export const fetchAccuracy = () => request<AccuracyReport>("/accuracy");
export const fetchReplay = () => request<ReplayState>("/replay");
export const postReplay = (body: ReplayRequest) => post<ReplayState>("/replay", body);
export const postAlternatives = (flightId: string) =>
  post<AlternativesResponse>(`/flights/${encodeURIComponent(flightId)}/alternatives`, {});
export const postQuestion = (flightId: string, question: string) =>
  post<Answer>(`/flights/${encodeURIComponent(flightId)}/question`, { question });

export const reportUrl = (flightId: string, decisionId: string) =>
  `${API_BASE}/flights/${encodeURIComponent(flightId)}/report.pdf?decision_id=${encodeURIComponent(decisionId)}`;
