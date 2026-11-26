import { useQuery } from "@tanstack/react-query";
import { fetchHealth } from "../api";

export function TopBar() {
  const health = useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    refetchInterval: 30_000,
    retry: false,
  });
  const status = health.isError ? "unreachable" : health.isSuccess ? "ok" : "checking";

  return (
    <header className="topbar">
      <h1>SkyCheck I-4</h1>
      <span className="feeds" data-testid="feed-freshness">
        Feeds: not loaded yet
      </span>
      <span className={`health health-${status}`} data-testid="api-health">
        API: {status}
      </span>
    </header>
  );
}
