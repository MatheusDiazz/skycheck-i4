import { useQuery } from "@tanstack/react-query";
import { useDecisionModal } from "../store/decisionModal";
import { fetchAlerts, fetchBriefing, fetchDecisions, fetchRoster } from "../api/m4";

export const useBriefing = (flightId: string) => {
  const modalOpen = useDecisionModal((s) => s.open);
  return useQuery({
    queryKey: ["briefing", flightId],
    queryFn: () => fetchBriefing(flightId),
    // Paused while a decision modal is open so the snapshot hash under it cannot change.
    refetchInterval: modalOpen ? false : 60_000,
  });
};
export const useDecisions = () =>
  useQuery({ queryKey: ["decisions"], queryFn: fetchDecisions, refetchInterval: 30_000 });
export const useRoster = () => useQuery({ queryKey: ["roster"], queryFn: fetchRoster, staleTime: 300_000 });
export const useAlerts = () => useQuery({ queryKey: ["alerts"], queryFn: fetchAlerts, refetchInterval: 30_000 });
