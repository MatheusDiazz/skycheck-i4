import { useMutation } from "@tanstack/react-query";
import { errorDetail } from "../api/m4";
import { postAlternatives } from "../api/m9";
import { formatLocalTime, formatUtcTime } from "../lib/feedAge";
import { optionToChoice } from "../lib/qaView";
import { COLOR_ICON, COLOR_LABEL } from "../lib/segmentView";
import { useAlternative } from "../store/alternative";

/** Proposals only. Choosing one pre-fills the decision; the dispatcher still decides (rule 6). */
export function AlternativesPanel({ flightId }: { flightId: string }) {
  const m = useMutation({ mutationFn: () => postAlternatives(flightId) });
  const chosen = useAlternative((s) => (s.flightId === flightId ? s.choice : null));
  const choose = useAlternative((s) => s.choose);
  return (
    <section className="alternatives" data-testid="alternatives" aria-label="Alternatives">
      <button type="button" disabled={m.isPending} data-testid="btn-alternatives" onClick={() => m.mutate()}>
        {m.isPending ? "Searching…" : "Suggest alternative"}
      </button>
      {m.isError && (
        <p className="err" role="alert">
          Could not get alternatives: {errorDetail(m.error)}
        </p>
      )}
      {m.data && (
        <>
          {m.data.options.length === 0 && (
            <p className="notice" data-testid="alt-note">
              {m.data.note ?? "No option passes every check."} ({m.data.searched} checked)
            </p>
          )}
          <ul className="alt-list">
            {m.data.options.map((o) => {
              const isChosen = chosen?.departure_at === o.departure_at && chosen.destination === o.destination;
              return (
                <li key={`${o.departure_at}-${o.destination}`} data-testid="alt-option">
                  <div>
                    {o.summary} <span className="sim-tag">SIM</span>
                  </div>
                  <div>
                    <span className={`color-chip color-${o.status}`}>
                      <span aria-hidden="true">{COLOR_ICON[o.status]} </span>
                      {COLOR_LABEL[o.status]}
                    </span>{" "}
                    depart {formatLocalTime(o.departure_at)} ({formatUtcTime(o.departure_at)}) to {o.destination}
                  </div>
                  <button
                    type="button"
                    data-testid="alt-choose"
                    aria-pressed={isChosen}
                    onClick={() => choose(flightId, optionToChoice(o))}
                  >
                    {isChosen ? "Chosen" : "Choose this option"}
                  </button>
                </li>
              );
            })}
          </ul>
          <p className="muted">Proposal only. You still approve or hold below.</p>
        </>
      )}
    </section>
  );
}
