import { useEffect, useState } from "react";
import { useReplayState, useSetReplay } from "../hooks/useReplay";
import { errorDetail } from "../api/m4";
import { MAX_SPEED, MIN_SPEED, clampSpeed, replayBadgeText, replayClockText, replayNowIso } from "../lib/replayView";

/** Non-dismissable; shown on every screen while the server is in replay mode. */
export function ReplayBadge() {
  const q = useReplayState();
  const text = replayBadgeText(q.data);
  if (!text) return null;
  return (
    <div className="replay-mode-badge" role="status" data-testid="replay-mode-badge">
      {text}
    </div>
  );
}

export function ReplayPicker() {
  const q = useReplayState();
  const set = useSetReplay();
  const [date, setDate] = useState("");
  const [speed, setSpeed] = useState(1);
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const state = q.data;
  useEffect(() => {
    if (state) {
      setDate(state.mode === "replay" ? (state.date ?? "") : "");
      setSpeed(state.speed);
    }
  }, [state?.mode, state?.date, state?.speed]); // eslint-disable-line react-hooks/exhaustive-deps

  if (q.isError || !state || !state.mode) return null;
  const clock = state.mode === "replay" ? replayNowIso(state, q.dataUpdatedAt, nowMs) : null;
  return (
    <span className="replay-picker" data-testid="replay-picker">
      <label>
        <span className="muted">Data: </span>
        <select value={date} onChange={(e) => setDate(e.target.value)} data-testid="replay-date" aria-label="Replay date">
          <option value="">Live</option>
          {(state.available_dates ?? []).map((d) => (
            <option key={d} value={d}>
              Replay {d}
            </option>
          ))}
        </select>
      </label>
      <label>
        <span className="muted"> Speed </span>
        <input
          type="number"
          min={MIN_SPEED}
          max={MAX_SPEED}
          value={speed}
          disabled={date === ""}
          onChange={(e) => setSpeed(clampSpeed(Number(e.target.value)))}
          data-testid="replay-speed"
          aria-label="Replay speed"
          style={{ width: 52 }}
        />
        ×
      </label>
      <button
        type="button"
        disabled={set.isPending}
        data-testid="replay-start"
        onClick={() => set.mutate({ date: date === "" ? null : date, speed: clampSpeed(speed), start_at: null })}
      >
        {date === "" ? "Go live" : "Start replay"}
      </button>
      {set.isError && <span className="err"> {errorDetail(set.error)}</span>}
      {clock && (
        <span data-testid="replay-clock" className="muted">
          {" "}
          Replay clock {replayClockText(clock)}
        </span>
      )}
    </span>
  );
}
