import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Alert, BriefingView, Fact, FlightDetail, RosterUser } from "../api";
import { useUser } from "../store/user";
import { AlertRow } from "./AlertsPanel";
import { BriefingPanel } from "./BriefingPanel";
import { COLOR_CHANGED_MESSAGE, DecisionControls } from "./DecisionControls";
import { useBriefing } from "../hooks/useM4";
import { FlightPanel } from "./FlightPanel";

const roster: RosterUser[] = [
  { name: "Dana", role: "dispatcher" },
  { name: "Sam", role: "supervisor" },
];
const metar: Fact = {
  id: "F-METAR-KLAL-202607011740",
  kind: "metar",
  text: "KLAL visibility 2 mi",
  values: { visibility_mi: 2 },
  source: "METAR KLAL 011740Z",
  observed_at: "2026-07-01T17:48:00Z",
  raw_ref: "metar:KLAL:1",
  sim: false,
};
const view = (over: Partial<BriefingView> = {}, briefing: Partial<NonNullable<BriefingView["snapshot"]["briefing"]>> | null = {}): BriefingView =>
  ({
    allowed_actions: ["approve", "hold"],
    approve_needs_reason: false,
    snapshot_sha256: "abc123abc123abc123",
    snapshot: {
      cycle_id: "c1",
      valid_at: "2026-07-01T18:00:00Z",
      flight: { id: "SIM-1", sim: true, status: "green" },
      statuses: [],
      facts: [metar],
      briefing:
        briefing === null
          ? null
          : {
              flight_id: "SIM-1",
              generated_at: "2026-07-01T18:00:00Z",
              sentences: [{ text: "Visibility is 2 miles at KLAL.", fact_ids: [metar.id] }],
              facts: [metar],
              fallback: false,
              fallback_reason: null,
              model: "mock",
              sim: true,
              ...briefing,
            },
    },
    ...over,
  }) as unknown as BriefingView;

const wrap = (ui: React.ReactNode) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
};

let calls: { url: string; init?: RequestInit }[] = [];
function stubFetch(handler: (url: string, init?: RequestInit) => { status?: number; body: unknown }) {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      const r = handler(url, init);
      const status = r.status ?? 200;
      return { ok: status < 400, status, json: async () => r.body };
    }),
  );
}

beforeEach(() => {
  useUser.setState({ user: roster[0]! });
});
afterEach(() => vi.unstubAllGlobals());

describe("BriefingPanel", () => {
  it("renders sentences with tags and age, and a tag click shows the fact and raw record", async () => {
    stubFetch(() => ({ body: { feed: "metar", observed_at: "x", payload: "KLAL 011740Z 2SM" } }));
    wrap(<BriefingPanel view={view()} pending={false} error={false} />);
    expect(screen.getAllByTestId("sentence")).toHaveLength(1);
    expect(screen.getByTestId("sentence-age")).toHaveTextContent("12 min old");
    expect(screen.getByTestId("briefing-model")).toHaveTextContent("mock");
    await userEvent.click(screen.getByRole("button", { name: "METAR KLAL" }));
    const detail = screen.getByTestId("fact-detail");
    expect(detail).toHaveTextContent("KLAL visibility 2 mi");
    expect(detail).toHaveTextContent("visibility_mi: 2");
    expect(await screen.findByTestId("raw-payload")).toHaveTextContent("KLAL 011740Z 2SM");
    expect(calls[0]!.url).toContain("/raw/metar%3AKLAL%3A1");
  });

  it("shows the fallback notice and the fact list, never the sentences", () => {
    wrap(
      <BriefingPanel
        view={view({}, { fallback: true, fallback_reason: "number 5 not in facts", sentences: [{ text: "SECRET SENTENCE", fact_ids: [metar.id] }] })}
        pending={false}
        error={false}
      />,
    );
    expect(screen.getByTestId("fallback-notice")).toHaveTextContent(
      "Showing raw facts (briefing failed check: number 5 not in facts)",
    );
    expect(screen.getByTestId("fact-list")).toHaveTextContent("KLAL visibility 2 mi");
    expect(screen.queryByText(/SECRET SENTENCE/)).toBeNull();
    expect(screen.queryByTestId("sentences")).toBeNull();
  });

  it("shows the fact list when the briefing is null", () => {
    wrap(<BriefingPanel view={view({}, null)} pending={false} error={false} />);
    expect(screen.getByTestId("briefing-missing")).toBeInTheDocument();
    expect(screen.getByTestId("fact-list")).toBeInTheDocument();
  });
});

describe("DecisionControls", () => {
  const roster_ = () => ({ body: roster });

  it("renders only the allowed actions", () => {
    stubFetch(roster_);
    wrap(<DecisionControls flightId="SIM-1" view={view({ allowed_actions: ["hold", "override_approve"] })} />);
    expect(screen.queryByTestId("btn-approve")).toBeNull();
    expect(screen.getByTestId("btn-hold")).toBeInTheDocument();
    expect(screen.getByTestId("btn-override_approve")).toHaveTextContent("Go override · Supervisor");
  });

  it("yellow approve is disabled until a reason is typed, then posts the shown hash", async () => {
    stubFetch((url, init) =>
      url.endsWith("/roster")
        ? { body: roster }
        : init?.method === "POST"
          ? { body: { id: "d1", flight_id: "SIM-1", request: { action: "approve", user: "Dana" } } }
          : { body: [] },
    );
    wrap(<DecisionControls flightId="SIM-1" view={view({ approve_needs_reason: true })} />);
    await userEvent.click(screen.getByTestId("btn-approve"));
    const submit = screen.getByTestId("decision-submit");
    expect(submit).toBeDisabled();
    await userEvent.type(screen.getByTestId("decision-reason"), "gust front cleared");
    expect(submit).toBeEnabled();
    await userEvent.click(submit);
    await waitFor(() => expect(calls.some((c) => c.init?.method === "POST")).toBe(true));
    const post = calls.find((c) => c.init?.method === "POST")!;
    expect(JSON.parse(post.init!.body as string)).toMatchObject({
      action: "approve",
      reason: "gust front cleared",
      user: "Dana",
      role: "dispatcher",
      shown_snapshot_sha256: "abc123abc123abc123",
    });
  });

  it("green approve is a confirm dialog with no reason box", async () => {
    stubFetch(roster_);
    wrap(<DecisionControls flightId="SIM-1" view={view()} />);
    await userEvent.click(screen.getByTestId("btn-approve"));
    expect(screen.getByRole("dialog")).toHaveTextContent("Approve flight SIM-1?");
    expect(screen.queryByTestId("decision-reason")).toBeNull();
    expect(screen.getByTestId("decision-submit")).toBeEnabled();
  });

  it("override needs a reason and a supervisor other than the user", async () => {
    stubFetch(roster_);
    useUser.setState({ user: { name: "Sam", role: "supervisor" } });
    wrap(<DecisionControls flightId="SIM-1" view={view({ allowed_actions: ["hold", "override_approve"] })} />);
    await userEvent.click(screen.getByTestId("btn-override_approve"));
    const confirmer = await screen.findByTestId("confirmer");
    // Sam is the only supervisor and is the current user: no valid choice.
    expect(within(confirmer).queryByRole("option", { name: /Sam/ })).toBeNull();
    expect(screen.getByTestId("decision-submit")).toBeDisabled();
  });

  it("override enables once reason and another supervisor are chosen", async () => {
    stubFetch(roster_);
    wrap(<DecisionControls flightId="SIM-1" view={view({ allowed_actions: ["hold", "override_approve"] })} />);
    await userEvent.click(screen.getByTestId("btn-override_approve"));
    await userEvent.type(screen.getByTestId("decision-reason"), "medevac");
    expect(screen.getByTestId("decision-submit")).toBeDisabled();
    await screen.findByRole("option", { name: /Sam/ });
    await userEvent.selectOptions(screen.getByTestId("confirmer"), "Sam");
    expect(screen.getByTestId("decision-submit")).toBeEnabled();
  });

  it("409 color_changed asks for a new briefing", async () => {
    stubFetch((url, init) =>
      init?.method === "POST"
        ? { status: 409, body: { detail: { reason: "color_changed", current: "red" } } }
        : { body: url.endsWith("/roster") ? roster : [] },
    );
    wrap(<DecisionControls flightId="SIM-1" view={view()} />);
    await userEvent.click(screen.getByTestId("btn-approve"));
    await userEvent.click(screen.getByTestId("decision-submit"));
    expect(await screen.findByTestId("decision-notice")).toHaveTextContent(COLOR_CHANGED_MESSAGE);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["stale_snapshot", "A newer data cycle arrived"],
    ["decided_since", "Another decision was recorded"],
    ["departure_passed", "departure time has passed"],
    ["action_not_allowed", "isn't allowed at the current color"],
    ["unknown_snapshot", "(unknown_snapshot)"],
    ["something_new", "(something_new)"],
  ])("409 %s closes the modal and shows a human message", async (reason, text) => {
    stubFetch((url, init) =>
      init?.method === "POST"
        ? { status: 409, body: { detail: { reason } } }
        : { body: url.endsWith("/roster") ? roster : [] },
    );
    wrap(<DecisionControls flightId="SIM-1" view={view()} />);
    await userEvent.click(screen.getByTestId("btn-approve"));
    await userEvent.click(screen.getByTestId("decision-submit"));
    const notice = await screen.findByTestId("decision-notice");
    expect(notice).toHaveTextContent(text);
    expect(notice.textContent).not.toBe(reason);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("409 clears the briefing and refreshes flights, decisions and alerts", async () => {
    stubFetch((url, init) =>
      init?.method === "POST"
        ? { status: 409, body: { detail: { reason: "stale_snapshot" } } }
        : { body: url.endsWith("/roster") ? roster : [] },
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const spy = vi.spyOn(client, "invalidateQueries");
    const reset = vi.spyOn(client, "resetQueries");
    render(
      <QueryClientProvider client={client}>
        <DecisionControls flightId="SIM-1" view={view()} />
      </QueryClientProvider>,
    );
    await userEvent.click(screen.getByTestId("btn-approve"));
    await userEvent.click(screen.getByTestId("decision-submit"));
    await screen.findByTestId("decision-notice");
    const keys = spy.mock.calls.map((c) => (c[0] as { queryKey: unknown[] }).queryKey[0]);
    expect(keys).toEqual(expect.arrayContaining(["flights", "decisions", "alerts"]));
    expect(reset).toHaveBeenCalledWith({ queryKey: ["briefing", "SIM-1"], exact: true });
  });

  it("only requests a briefing on click and ignores query invalidation", async () => {
    stubFetch(() => ({ body: view() }));
    const client = new QueryClient();
    function ManualBriefing() {
      const b = useBriefing("SIM-1");
      return (
        <>
          <button onClick={() => void b.refetch()}>Generate briefing</button>
          {b.data && <p>Briefing ready</p>}
        </>
      );
    }
    render(<QueryClientProvider client={client}><ManualBriefing /></QueryClientProvider>);
    const key = { queryKey: ["briefing", "SIM-1"] };
    await client.invalidateQueries(key);
    expect(calls).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Generate briefing" }));
    await screen.findByText("Briefing ready");
    await client.invalidateQueries(key);
    expect(calls.map((call) => call.url)).toEqual(["/api/flights/SIM-1/briefing"]);
  });

  it("empty allowed_actions says why no decision is possible", () => {
    const v = view({ allowed_actions: [] });
    (v.snapshot.flight as { departure_at: string }).departure_at = "2026-07-01T17:00:00Z";
    (v.snapshot.flight as { state: string }).state = "scheduled";
    wrap(<DecisionControls flightId="SIM-1" view={v} />);
    expect(screen.getByTestId("no-decision")).toHaveTextContent("No decision possible: departure time has passed");
  });

  it("other 4xx shows the server detail inside the dialog", async () => {
    stubFetch((url, init) =>
      init?.method === "POST"
        ? { status: 422, body: { detail: "supervisor must differ from user" } }
        : { body: url.endsWith("/roster") ? roster : [] },
    );
    wrap(<DecisionControls flightId="SIM-1" view={view()} />);
    await userEvent.click(screen.getByTestId("btn-approve"));
    await userEvent.click(screen.getByTestId("decision-submit"));
    expect(await screen.findByTestId("decision-error")).toHaveTextContent("supervisor must differ from user");
  });
});

describe("AlertRow", () => {
  const alert: Alert = {
    id: "A1",
    kind: "weather_change",
    message: "LAL-TPA turned red",
    flight_id: "SIM-1",
    segment_id: "LAL-TPA",
    created_at: "2026-07-01T18:00:00Z",
    seen_by: null,
    seen_at: null,
    sim: true,
    fact_ids: [],
  };
  it("posts Seen with the current user", async () => {
    stubFetch(() => ({ body: { ...alert, seen_by: "Dana" } }));
    wrap(<ul><AlertRow alert={alert} /></ul>);
    expect(screen.getByText("SIM")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Seen" }));
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    expect(calls[0]!.url).toContain("/alerts/A1/seen");
    expect(JSON.parse(calls[0]!.init!.body as string)).toEqual({ user: "Dana", role: "dispatcher" });
  });
  it("shows who saw a seen alert", () => {
    wrap(<ul><AlertRow alert={{ ...alert, seen_by: "Sam", seen_at: "2026-07-01T18:05:00Z" }} /></ul>);
    expect(screen.getByTestId("alert-seen")).toHaveTextContent("Acknowledged at 2:05 PM EDT");
    expect(screen.queryByRole("button", { name: "Seen" })).toBeNull();
  });
});

describe("FlightPanel integration", () => {
  it("shows the briefing and tag-resolved facts", async () => {
    stubFetch((url) => ({ body: url.includes("/briefing") ? view() : roster }));
    const detail = {
      flight: { id: "SIM-1", sim: true, origin: "TPA", destination: "ORL", route_id: "ORL-TPA", timings: [], status: "green", state: "scheduled", departure_at: "2026-07-01T18:00:00Z" },
      statuses_at_eta: [],
    } as unknown as FlightDetail;
    wrap(<FlightPanel detail={detail} facts={[]} onClose={() => {}} />);
    expect(screen.queryByTestId("sentences")).toBeNull();
    expect(screen.queryByTestId("btn-approve")).toBeNull();
    expect(calls.some((call) => call.url.endsWith("/briefing"))).toBe(false);
    await userEvent.click(screen.getByTestId("generate-briefing"));
    expect(await screen.findByTestId("sentences")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("TPA → ORL");
  });
});
