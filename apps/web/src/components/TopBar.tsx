import { anyRed, formatLocalTime, formatUtcTime } from "../lib/feedAge";
import { useFreshness } from "../hooks/useFreshness";
import { UserPicker } from "./UserPicker";
import { ReplayPicker } from "./ReplayControls";

export function TopBar() {
  const { chips } = useFreshness();
  const red = anyRed(chips);
  return (
    <header className="topbar">
      <h1>SkyCheck I-4</h1>
      <span className="feeds" data-testid="feed-freshness">
        {chips.map((c) => (
          <span
            key={c.feed}
            className={`chip ${c.red ? "chip-red" : "chip-ok"}`}
            data-testid={`feed-chip-${c.feed}`}
            data-state={c.state}
            title={
              c.lastSuccessAt
                ? `UTC ${formatUtcTime(c.lastSuccessAt)}${c.error ? ` | ${c.error}` : ""}`
                : (c.error ?? "no data")
            }
          >
            <span aria-hidden="true">{c.red ? "▲ " : "● "}</span>
            {c.text}
            {c.lastSuccessAt && <span className="chip-time"> ({formatLocalTime(c.lastSuccessAt)})</span>}
          </span>
        ))}
      </span>
      <ReplayPicker />
      <UserPicker />
      <span
        className={`indicator ${red ? "indicator-red" : "indicator-ok"}`}
        data-testid="feed-indicator"
        role="status"
      >
        {red ? "▲ Data stale or missing" : "● Feeds fresh"}
      </span>
    </header>
  );
}
