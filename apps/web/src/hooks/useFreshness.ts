import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { fetchFreshness } from "../api";
import { FRESHNESS_REFETCH_MS } from "../lib/feedThresholds";
import { buildChips, type FeedChip, type FreshnessInput } from "../lib/feedAge";

export const AGE_TICK_MS = 15_000;

export function useFreshness(): { chips: FeedChip[]; nowMs: number } {
  const q = useQuery({
    queryKey: ["freshness"],
    queryFn: fetchFreshness,
    refetchInterval: FRESHNESS_REFETCH_MS,
    retry: false,
  });
  const [nowMs, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), AGE_TICK_MS);
    return () => clearInterval(id);
  }, []);
  // Loading and error both read as "no data": unknown is never green.
  const input: FreshnessInput =
    q.data && !q.isError
      ? { kind: "data", feeds: q.data, fetchedAtMs: q.dataUpdatedAt }
      : { kind: "error" };
  return { chips: buildChips(input, nowMs), nowMs };
}
