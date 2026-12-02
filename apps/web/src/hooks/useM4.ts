import { useQuery } from "@tanstack/react-query";
import { fetchAlerts, fetchBriefing, fetchDecisions, fetchRoster } from "../api/m4";

export const useBriefing = (flightId: string) =>
  useQuery({
    queryKey: ["briefing", flightId],
    queryFn: () => fetchBriefing(flightId),
    enabled: false,
    retry: false,
  });
export const useDecisions = () =>
  useQuery({ queryKey: ["decisions"], queryFn: fetchDecisions, refetchInterval: 30_000 });
export const useRoster = () => useQuery({ queryKey: ["roster"], queryFn: fetchRoster, staleTime: 300_000 });
export const useAlerts = () => useQuery({ queryKey: ["alerts"], queryFn: fetchAlerts, refetchInterval: 30_000 });
