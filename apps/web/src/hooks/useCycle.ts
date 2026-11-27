import { useQuery } from "@tanstack/react-query";
import { fetchCorridor, fetchRaw } from "../api";

export function useCycle() {
  return useQuery({ queryKey: ["corridor"], queryFn: fetchCorridor, refetchInterval: 60_000 });
}

export function useRaw(ref: string | null) {
  return useQuery({ queryKey: ["raw", ref], queryFn: () => fetchRaw(ref as string), enabled: ref !== null });
}
