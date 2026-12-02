import { useInspectionQuery } from "./useInspection";
import { fetchLayer, type LayerName } from "../api";

export function useLayer(name: LayerName, enabled = true) {
  return useInspectionQuery({
    queryKey: ["layer", name],
    queryFn: () => fetchLayer(name),
    staleTime: 5 * 60_000,
    enabled,
  });
}
