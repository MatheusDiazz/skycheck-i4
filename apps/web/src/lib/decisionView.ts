import type { AlternativeChoice, BriefingView, DecisionAction, Fact, HoldReasonCode, RosterUser } from "../api";
import { formatAge } from "./feedAge";

export const HOLD_LABELS: Record<HoldReasonCode, string> = {
  weather_at_eta: "Weather at ETA",
  no_data: "Missing or stale data",
  traffic: "Traffic",
  aircraft_or_crew: "Aircraft or crew",
  vertiport: "Vertiport",
  other: "Other",
};

export const HOLD_CODES = Object.keys(HOLD_LABELS) as HoldReasonCode[];

export interface ActionButton {
  action: DecisionAction;
  label: string;
}

/** Buttons come straight from the server's allowed_actions; the client adds none. */
export function actionButtons(view: BriefingView | undefined): ActionButton[] {
  if (!view) return [];
  return view.allowed_actions.map((action) => ({
    action,
    label: action === "approve" ? "Go · Approve" : action === "hold" ? "No-go · Hold" : "Go override · Supervisor",
  }));
}

/**
 * The alternative rides only on an approve made via "Approve alternative" (rule 6:
 * the server rejects it on any other action). Hold and override never carry one.
 */
export function alternativeFor(
  action: DecisionAction,
  viaAlternative: boolean,
  chosen: AlternativeChoice | null,
): AlternativeChoice | null {
  return action === "approve" && viaAlternative ? chosen : null;
}

export interface DraftInput {
  action: DecisionAction;
  reason: string;
  holdCode: HoldReasonCode | "";
  /** Name of the chosen supervisor, "" when none. */
  confirmer: string;
  user: RosterUser | null;
  needsReason: boolean;
}

/** Whether the submit button may be enabled. The server enforces every rule again. */
export function canSubmit(d: DraftInput): boolean {
  if (!d.user) return false;
  const reason = d.reason.trim();
  switch (d.action) {
    case "approve":
      return !d.needsReason || reason.length > 0;
    case "hold":
      return d.holdCode !== "";
    case "override_approve":
      return reason.length > 0 && d.confirmer !== "" && d.confirmer !== d.user.name;
  }
}

/** Supervisors from the roster other than the current user. */
export function supervisorChoices(roster: RosterUser[] | undefined, user: RosterUser | null): RosterUser[] {
  return (roster ?? []).filter((r) => r.role === "supervisor" && r.name !== user?.name);
}

/** Short label for a source tag, e.g. "METAR KLAL", "Rule", "Model". */
export function tagLabel(id: string, fact: Fact | undefined): string {
  if (!fact) return id;
  const ident = id.split("-")[2];
  switch (fact.kind) {
    case "metar":
    case "taf":
    case "pirep":
      return ident && !/^\d+$/.test(ident) ? `${fact.kind.toUpperCase()} ${ident}` : fact.kind.toUpperCase();
    case "cwa":
    case "gairmet":
      return fact.kind === "cwa" ? "CWA" : "G-AIRMET";
    case "rule":
      return "Rule";
    case "prediction":
      return "Model";
    case "traffic":
      return "Traffic";
    case "timing":
      return "Timing";
    case "freshness":
      return "Freshness";
  }
}

export function factMap(...lists: (Fact[] | undefined)[]): Map<string, Fact> {
  const m = new Map<string, Fact>();
  for (const l of lists) for (const f of l ?? []) if (!m.has(f.id)) m.set(f.id, f);
  return m;
}

/**
 * Age of the newest cited fact, measured at `refIso` (the briefing time, so a
 * replayed day shows the age the dispatcher would have seen). Null when no
 * cited fact is known.
 */
export function newestFactAge(
  ids: string[],
  facts: Map<string, Fact>,
  refIso: string,
): { observedAt: string; text: string } | null {
  let best: Fact | null = null;
  for (const id of ids) {
    const f = facts.get(id);
    if (f && (!best || Date.parse(f.observed_at) > Date.parse(best.observed_at))) best = f;
  }
  if (!best) return null;
  return {
    observedAt: best.observed_at,
    text: formatAge((Date.parse(refIso) - Date.parse(best.observed_at)) / 1000),
  };
}

export function shortSha(sha: string): string {
  return sha.slice(0, 12);
}
