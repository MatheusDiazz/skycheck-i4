import { useQuery, type QueryClient, type UseQueryOptions } from "@tanstack/react-query";
import { create } from "zustand";

interface CapturedQuery {
  data: unknown;
  dataUpdatedAt: number;
  status: "pending" | "error" | "success";
}

interface Inspection {
  wallMs: number;
  queries: Map<string, CapturedQuery>;
}

export const useInspection = create<{ snapshot: Inspection | null }>(() => ({ snapshot: null }));

export function pauseInspection(client: QueryClient) {
  const wallMs = Date.now();
  const queries = new Map<string, CapturedQuery>();
  for (const { queryKey, state } of client.getQueryCache().getAll()) {
    const { data, dataUpdatedAt, status } = state;
    queries.set(JSON.stringify(queryKey), { data, dataUpdatedAt, status });
  }
  useInspection.setState({ snapshot: { wallMs, queries } });
}

export function useInspectionQuery<T>(options: UseQueryOptions<T>) {
  const query = useQuery(options);
  const snapshot = useInspection((state) => state.snapshot);
  if (!snapshot) return query;
  const saved = snapshot.queries.get(JSON.stringify(options.queryKey));
  return {
    ...query,
    data: saved?.data as T | undefined,
    dataUpdatedAt: saved?.dataUpdatedAt ?? 0,
    isError: saved?.status === "error",
    isPending: !saved || saved.status === "pending",
    isFetching: false,
  };
}

export function useInspectionWallTime() {
  return useInspection((state) => state.snapshot?.wallMs);
}
