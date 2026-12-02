import { useInspectionQuery } from "./useInspection";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { fetchReplay, postReplay } from "../api/m9";
import type { ReplayRequest } from "../api";
import { useUi } from "../store/ui";
import { useAlternative } from "../store/alternative";

export const useReplayState = () =>
  useInspectionQuery({ queryKey: ["replay"], queryFn: fetchReplay, refetchInterval: 30_000, retry: false });

export function useSetReplay() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: ReplayRequest) => postReplay(body),
    onSuccess: async (state) => {
      qc.setQueryData(["replay"], state);
      useUi.getState().selectFlight(null);
      useAlternative.getState().clear();
      // Everything on screen came from the old clock.
      await qc.invalidateQueries();
    },
  });
}
