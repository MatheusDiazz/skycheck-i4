import type { KeyboardEvent } from "react";
import type { CycleResult } from "../api";
import { HORIZONS, horizonLabel, horizonName } from "../lib/horizon";
import { useUi } from "../store/ui";

/** Segmented Now / +1 h / +2 h / +3 h control (radiogroup; arrow keys move). */
export function TimeSlider({ cycle }: { cycle: CycleResult | undefined }) {
  const horizon = useUi((s) => s.horizonMin);
  const set = useUi((s) => s.setHorizon);
  const onKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    const i = HORIZONS.findIndex((h) => h === horizon);
    const next =
      e.key === "ArrowRight" || e.key === "ArrowDown" ? i + 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? i - 1 : null;
    if (next === null) return;
    e.preventDefault();
    const h = HORIZONS[Math.min(HORIZONS.length - 1, Math.max(0, next))] ?? 0;
    set(h);
    (e.currentTarget.parentElement?.querySelector(`[data-h="${h}"]`) as HTMLElement | null)?.focus();
  };
  return (
    <div className="time-slider" data-testid="time-slider">
      <h2 className="rail-title">
        Time shown
      </h2>
      <div role="radiogroup" aria-label="Forecast time">
        {HORIZONS.map((h) => (
          <button
            key={h}
            type="button"
            role="radio"
            data-h={h}
            aria-checked={horizon === h}
            tabIndex={horizon === h ? 0 : -1}
            onClick={() => set(h)}
            onKeyDown={onKey}
          >
            {horizonName(h)}
          </button>
        ))}
      </div>
      <span data-testid="slider-time">{horizonLabel(cycle, horizon)}</span>
    </div>
  );
}
