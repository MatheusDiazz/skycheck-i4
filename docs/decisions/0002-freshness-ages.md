# 0002: How feed ages are computed and judged

- **Status:** accepted, 2026-11-26
- **Context:** the M1 safety reviews (two passes) found that ages computed in replay mode were compared against the wall clock, and that the traffic limit equalled the 5-minute cycle interval.

## Decisions

1. **Per-feed limits** (`core/thresholds.py::feed_max_age_s`):
   - **traffic** uses `TRAFFIC_MAX_AGE` = **360 s**, the 5-min cycle plus a 60 s margin. With 300 s, traffic went stale for a few seconds before every cycle. That failed safe, but it made a red flicker in the demo that meant nothing.
   - Every other feed uses `FEED_FETCH_MAX_AGE` = 15 min (3 missed cycles).
   - Both are `TEAM DEMO SETTING`s and are shown in the UI. The web app repeats them in `apps/web/src/lib/feedThresholds.ts`, which can only make a chip redder.
2. **Replay gap for traffic** (`REPLAY_MAX_GAP_TRAFFIC`) stays at **300 s**, kept separate from the freshness limit. The recorder polls traffic every 60 s, so any gap longer than 300 s really is an outage.
3. **Age seen by a reader** = `(valid_at - last_success_at) + (wall_now - written_at)`.
   - The first term is how old the data was, in replay time, when the cycle ran.
   - The second term is real time since the worker wrote the result. It measures whether the worker is alive.
   - At replay speeds above 1x the sum understates replay-time age. That is acceptable for **feed liveness** only. The **90-min METAR rule (M2) is judged in replay time at the cycle** (`valid_at - observed_at`), never with this formula.
4. **Clock skew and future times:**
   - A gap of up to 5 s (`FUTURE_AGE_TOLERANCE`) is clamped to 0.
   - A `last_success_at` further in the future counts as **stale**.
   - A reader clock more than 5 s behind the writer makes **every** feed stale, so that skew can never hide age.
5. **Replay resume on cold start:**
   - The worker resumes replay time from the stored result **only** if that result is a replay of the **same day**.
   - An explicit `SKYCHECK_REPLAY_START` always wins.
   - A stored result that can't be read is treated as absent. Every feed then has no success time, so it is stale, which fails safe.

## Consequences

- The demo top bar is fresh during normal replay. It turns red within one cycle when a feed or station is disabled, and within 6 min if the worker dies.
- M2 must re-age `/api/corridor` the same way. If `wall_now - written_at` passes a limit, the API returns segment colors as red `NO_DATA` instead of serving stale colors forever.
