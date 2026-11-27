import { useQuery } from "@tanstack/react-query";
import { fetchLayer, type LayerName } from "../api";

export function useLayer(name: LayerName, enabled = true) {
  return useQuery({
    queryKey: ["layer", name],
    queryFn: () => fetchLayer(name),
    staleTime: 5 * 60_000,
    enabled,
  });
}
