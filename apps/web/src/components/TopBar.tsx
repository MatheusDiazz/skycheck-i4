import type { ReactNode } from "react";
import { anyRed, formatLocalTime, formatUtcTime } from "../lib/feedAge";
import { useFreshness } from "../hooks/useFreshness";
import { UserPicker } from "./UserPicker";
import { ReplayBadge, ReplayPicker } from "./ReplayControls";

/** Navy app header: identity and screens, replay context, who is deciding, then every feed's age. */
export function TopBar({ children }: { children?: ReactNode }) {
  const { chips } = useFreshness();
  const red = anyRed(chips);
  const redCount = chips.filter((c) => c.red).length;
  return (
    <header className="topbar">
      <div className="topbar-row">
        <div className="brand">
          <span className="brand-mark" aria-hidden="true">
            I-4
          </span>
          <div className="brand-text">
            <h1>SkyCheck I-4</h1>
            <span className="brand-sub">Air-taxi weather go/no-go</span>
          </div>
        </div>
        {children}
        <div className="topbar-context">
          <ReplayBadge />
          <ReplayPicker />
        </div>
        <div className="topbar-actions">
          <UserPicker />
          <span
            className={`indicator ${red ? "indicator-red" : "indicator-ok"}`}
            data-testid="feed-indicator"
            role="status"
          >
            {red ? "▲ Data stale or missing" : "● Feeds fresh"}
          </span>
        </div>
      </div>
      <div className="feed-strip">
        <span className="strip-label">
          Feeds
          {redCount > 0 ? (
            <span className="strip-count">{redCount} need attention</span>
          ) : (
            <span className="strip-ok">all fresh</span>
          )}
        </span>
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
      </div>
    </header>
  );
}
