import { useInspectionQuery } from "./useInspection";
import { fetchFlights } from "../api";
import { maskFlights } from "../lib/liveness";
import { useUsable } from "./useLiveness";

/** When not usable, flights stay listed but every status is red and `lost` is true. */
export function useFlights() {
  const q = useInspectionQuery({ queryKey: ["flights"], queryFn: fetchFlights, refetchInterval: 60_000 });
  const usable = useUsable(q);
  return { ...q, data: maskFlights(q.data, usable), usable, lost: !usable && !q.isPending };
}
