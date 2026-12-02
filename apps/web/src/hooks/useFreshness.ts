import { useInspectionQuery, useInspectionWallTime } from "./useInspection";
import { useEffect, useState } from "react";
import { fetchFreshness } from "../api";
import { useReplayState } from "./useReplay";
import { FRESHNESS_REFETCH_MS } from "../lib/feedThresholds";
import { replayNowIso } from "../lib/replayView";
import { buildChips, type FeedChip, type FreshnessInput } from "../lib/feedAge";

export const AGE_TICK_MS = 15_000;

export function useFreshness(): { chips: FeedChip[]; nowMs: number } {
  const q = useInspectionQuery({
    queryKey: ["freshness"],
    queryFn: fetchFreshness,
    refetchInterval: FRESHNESS_REFETCH_MS,
    retry: false,
  });
  const replay = useReplayState();
  const inspectionTime = useInspectionWallTime();
  const [nowMs, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), AGE_TICK_MS);
    return () => clearInterval(id);
  }, []);
  // Loading and error both read as "no data": unknown is never green.
  // In replay the age is measured on the replay clock; until that is known, stay red.
  const rs = replay.data;
  const replayMode = rs?.mode === "replay";
  const clockReady = replayMode || (rs && rs.mode === "live");
  const input: FreshnessInput =
    q.data && !q.isError && clockReady
      ? {
          kind: "data",
          feeds: q.data,
          fetchedAtMs: q.dataUpdatedAt,
          clock: replayMode
            ? replayClockAt(rs, replay.dataUpdatedAt, q.dataUpdatedAt)
            : undefined,
        }
      : { kind: "error" };
  const displayTime = inspectionTime ?? nowMs;
  return { chips: buildChips(input, displayTime), nowMs: displayTime };
}

/** Replay clock reading at the moment the freshness answer arrived. */
function replayClockAt(rs: NonNullable<ReturnType<typeof useReplayState>["data"]>, rsFetchedMs: number, freshMs: number) {
  return { atFetchMs: Date.parse(replayNowIso(rs, rsFetchedMs, freshMs)), speed: rs.speed };
}
