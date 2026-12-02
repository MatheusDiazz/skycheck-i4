import { useInspectionQuery } from "./useInspection";
import { useQuery } from "@tanstack/react-query";
import { fetchCorridor, fetchRaw } from "../api";
import { useUsable } from "./useLiveness";

/** `data` is undefined (so every segment is red NO DATA) unless the cycle is fresh and the last fetch succeeded. */
export function useCycle() {
  const q = useInspectionQuery({ queryKey: ["corridor"], queryFn: fetchCorridor, refetchInterval: 60_000 });
  const usable = useUsable(q);
  return { ...q, data: usable ? q.data : undefined, usable, lost: !usable && !q.isPending };
}

export function useRaw(ref: string | null) {
  return useQuery({ queryKey: ["raw", ref], queryFn: () => fetchRaw(ref as string), enabled: ref !== null });
}
