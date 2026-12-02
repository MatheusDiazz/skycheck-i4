import type { CycleResult } from "../api";
import { COLOR_ICON, segmentView } from "../lib/segmentView";
import { useUi } from "../store/ui";

/** Accessible alternative to clicking the map: one button per segment, id left, status right. */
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
              className="segment-row"
              data-color={v.color}
              aria-label={`Segment ${id}: ${v.label}`}
              aria-pressed={selected === id}
              onClick={() => select(id)}
            >
              <span className="segment-row-id">{id}</span>
              <span className={`color-chip color-${v.color}`}>
                <span aria-hidden="true">{COLOR_ICON[v.color]} </span>
                {v.label}
              </span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}
