import { useState } from "react";
import type { PirepView } from "../api";
import { useRaw } from "../hooks/useCycle";
import { pirepChip, pirepSummary } from "../lib/pirepView";
import { formatLocalTime } from "../lib/feedAge";

function PirepRaw({ refId }: { refId: string }) {
  const [open, setOpen] = useState(false);
  const q = useRaw(open ? refId : null);
  return (
    <span>
      <button type="button" className="link" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        raw {refId}
      </button>
      {open && q.isError && <span className="err"> raw report unavailable</span>}
      {/* untrusted text: rendered as text only, never as HTML */}
      {open && q.data && <pre data-testid="pirep-raw">{q.data.payload}</pre>}
    </span>
  );
}

export function PirepItems({ pireps }: { pireps: PirepView[] }) {
  if (pireps.length === 0) return <p className="muted">None.</p>;
  return (
    <ul data-testid="pirep-items">
      {pireps.map((p) => {
        const c = pirepChip(p);
        return (
          <li key={p.id} data-testid="pirep-item">
            <span className={`pirep-chip chip-${c.color}`} data-testid="pirep-chip">
              {c.label}
            </span>{" "}
            {p.sim && (
              <>
                <span className="sim-tag" data-testid="pirep-sim">
                  SIM
                </span>{" "}
              </>
            )}
            {pirepSummary(p)}{" "}
            <span className="muted">
              {formatLocalTime(p.observed_at)} · {p.reason}
            </span>{" "}
            {p.raw_ref && <PirepRaw refId={p.raw_ref} />}
          </li>
        );
      })}
    </ul>
  );
}

export function PirepPanel({ pireps }: { pireps: PirepView[] | undefined }) {
  return (
    <section className="pirep-panel" aria-label="PIREPs" data-testid="pirep-panel">
      <h3>PIREPs</h3>
      <PirepItems pireps={pireps ?? []} />
    </section>
  );
}
