import { useInspectionWallTime } from "./useInspection";
import { useEffect, useState } from "react";
import { LIVENESS_TICK_MS, isUsable } from "../lib/liveness";

/** Shared "is this query's data safe to show" check, re-evaluated on a timer. */
export function useUsable(q: { data: unknown; isError: boolean; dataUpdatedAt: number }): boolean {
  const inspectionTime = useInspectionWallTime();
  const [nowMs, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), LIVENESS_TICK_MS);
    return () => clearInterval(id);
  }, []);
  // Also compare against the real clock so a render between ticks is never optimistic.
  return isUsable({
    hasData: q.data !== undefined,
    isError: q.isError,
    dataUpdatedAt: q.dataUpdatedAt,
    nowMs: inspectionTime ?? Math.max(nowMs, Date.now()),
  });
}
