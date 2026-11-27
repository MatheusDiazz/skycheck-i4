import type { CycleResult } from "../api";
import { COLOR_ICON, segmentView } from "../lib/segmentView";
import { useUi } from "../store/ui";

/** Accessible alternative to clicking the map: one button per segment. */
export function SegmentList({ ids, cycle }: { ids: string[]; cycle: CycleResult | undefined }) {
  const selected = useUi((s) => s.selectedSegment);
  const select = useUi((s) => s.selectSegment);
  return (
    <ul data-testid="segment-list" className="segment-list">
      {ids.map((id) => {
        const v = segmentView(id, cycle);
        return (
          <li key={id}>
            <button
              type="button"
              className={`color-chip color-${v.color}`}
              aria-label={`Segment ${id}: ${v.label}`}
              aria-pressed={selected === id}
              onClick={() => select(id)}
            >
              <span aria-hidden="true">{COLOR_ICON[v.color]} </span>
              {id} {v.label}
            </button>
          </li>
        );
      })}
    </ul>
  );
}
