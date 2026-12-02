import { forwardRef } from "react";
import type { FeedName } from "../api";
import { formatAge, formatLocalDateTime, formatUtcTime, type FeedChip } from "../lib/feedAge";

const STATE_TEXT = { ok: "Fresh", stale: "Stale", nodata: "No data" } as const;

/** What each feed is, in plain words. Descriptive only; it adds no metric. */
const FEED_DESCRIPTION: Record<FeedName, string> = {
  metar: "Airport weather observations",
  taf: "Airport weather forecasts",
  pirep: "Pilot weather reports",
  cwa: "Center weather advisories",
  gairmet: "Graphical airmen's advisories",
  traffic: "Aircraft positions",
  airspace: "Airspace boundaries",
};

/**
 * Dedicated view of the same chips the top bar shows (useFreshness): same data-clock
 * ages, same server stale flags. It decides nothing on its own.
 */
export const FeedHealth = forwardRef<HTMLHeadingElement, { chips: FeedChip[]; onBack: () => void }>(
  function FeedHealth({ chips, onBack }, headingRef) {
    const red = chips.filter((c) => c.red).length;
    return (
      <section className="feed-view" aria-labelledby="feed-view-heading" data-testid="feed-health">
        <button type="button" className="back-btn" onClick={onBack} data-testid="feed-back">
          <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M10 3.5 5.5 8l4.5 4.5" />
          </svg>
          Back to Monitor
        </button>
        <header className="feed-view-head">
          <div>
            <h2 id="feed-view-heading" ref={headingRef} tabIndex={-1}>
              Feed health
            </h2>
            <p>
              {red === 0 ? (
                <strong className="sum-ok">All {chips.length} feeds are fresh.</strong>
              ) : (
                <strong className="sum-red">
                  {red} of {chips.length} feeds need attention.
                </strong>
              )}{" "}
              A stale or missing feed turns the segments that depend on it red.
            </p>
          </div>
        </header>
        <p className="muted">
          Age is measured on the data clock (replay time in replay mode) from each feed&apos;s last successful
          update. Times are Eastern, UTC in brackets. Each feed&apos;s age limit is applied by the server, which
          marks the feed stale; the limits themselves are not sent to the browser.
        </p>
        <table className="feed-table" data-testid="feed-table">
          <colgroup>
            <col className="col-feed" />
            <col className="col-state" />
            <col className="col-age" />
            <col className="col-updated" />
            <col />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">Feed</th>
              <th scope="col">State</th>
              <th scope="col">Age</th>
              <th scope="col">Last successful update</th>
              <th scope="col">Problem</th>
            </tr>
          </thead>
          <tbody>
            {chips.map((c) => (
              <tr key={c.feed} className={c.red ? "row-red" : undefined} data-testid={`feed-row-${c.feed}`}>
                <th scope="row">
                  <span className="feed-name">{c.label}</span>
                  <span className="feed-desc">{FEED_DESCRIPTION[c.feed]}</span>
                </th>
                <td data-label="State">
                  <span className={`chip ${c.red ? "chip-red" : "chip-ok"}`}>
                    <span aria-hidden="true">{c.red ? "▲ " : "● "}</span>
                    {STATE_TEXT[c.state]}
                  </span>
                </td>
                <td data-label="Age">
                  <span>{c.ageMin === null ? <span className="muted">Unknown</span> : formatAge(c.ageMin * 60)}</span>
                </td>
                <td data-label="Last update">
                  {c.lastSuccessAt ? (
                    <span>
                      {formatLocalDateTime(c.lastSuccessAt)}{" "}
                      <span className="muted">({formatUtcTime(c.lastSuccessAt)})</span>
                    </span>
                  ) : (
                    <span className="muted">Never</span>
                  )}
                </td>
                <td data-label="Problem">
                  <span>{c.error ?? <span className="muted">None reported</span>}</span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    );
  },
);
