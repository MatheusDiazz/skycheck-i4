# 0006: Extra traffic age allowed in replay mode

- **Status:** accepted (decided by the data-lane owner, 2026-12-01)
- **Date:** 2026-12-01
- **Lane / author:** data

## Context
Since ADR 0005, `/api/corridor` makes stored segment statuses redder as the data ages, so a
dead worker turns the map red. For traffic the served age is

    (age of the traffic snapshot when the cycle ran) + (wall time since the cycle was written)

and traffic is red `NO_DATA` past `TRAFFIC_MAX_AGE` = 360 s. ADR 0002 set that as "5-min
cycle + 60 s margin". The margin covers the gap until the next cycle is stored.

In **replay** the first term is not zero. A replayed cycle uses the latest recorded snapshot,
and the recorder takes snapshots every 60 s with OpenSky credentials, or every
86400 / 400 = **216 s** anonymously (`docs/data-sources.md`). So the snapshot can already be
up to 216 s old when the cycle runs. That uses up the 60 s margin. The result: for up to about
half of every 5-min interval, every segment's traffic flickered red ("traffic data is 6.x min
old when served"), then went back to yellow when the next cycle landed. The committed demo
fixture shows this: its snapshot is 207 s old at cycle time, so traffic turned red 153 s after
each cycle.

It failed safe (red, never green), but it would have caused trouble in later milestones:
- Once the thunderstorm check (M2) and the weather model (M5) can produce yellow or green,
  whole segments and flight cards would flip red on a timer.
- The decision re-check (rule 7, 409 on a color mismatch) could reject an approve made during a
  flicker in the middle of the demo.
- A red that appears with no outage teaches people to ignore red, and judges test rule 2 live.

**Live** mode is unaffected. The worker fetches traffic during the cycle, so its age at cycle
time is about 0.

Options considered: (A) leave it and document it; (B) raise `TRAFFIC_MAX_AGE` everywhere; (C)
an extra allowance in replay only; (D) judge "fresh at cycle time" and "worker still alive"
separately; (E) record the demo day with OpenSky credentials. B was rejected because it would
weaken live freshness to hide a replay artifact.

## Decision
**Option C.** New threshold `REPLAY_TRAFFIC_ALLOWANCE` = **216 s** (`TEAM DEMO SETTING`), the
longest interval the recorder can use (the anonymous OpenSky budget). In replay only, the
traffic limit is `TRAFFIC_MAX_AGE + REPLAY_TRAFFIC_ALLOWANCE` = **576 s**:

- `thresholds.feed_max_age_s(feed, source)` adds the allowance only when
  `source == "replay"` and `feed == "traffic"`. Any other value, including a forgotten
  argument, gets the strict live limit.
- The mode comes from the cycle (`run_cycle(source_kind=...)`, stored as
  `CycleResult.source`). It is passed through `status_from_age`, `reage`, `feed_hits`,
  `segment_freshness`, `traffic_hits` and `serve_statuses`.
- Weather feeds get no allowance. They are recorded every 300 s against a 15-min limit, so
  they already have room.
- Every message about stale traffic in replay names the allowance and its source, e.g.
  "limit 9.6 min (6 min + 3.6 min replay recording allowance, TEAM DEMO SETTING)".
- **A live source is never judged as replay.** `run_cycle` requires `source_kind` (no
  default), and a `LiveSource` is always judged live, whatever label it is given.
- **Client.** The top bar used to re-check ages against its own hard-coded 360 s, so in
  replay the TRAFFIC chip went red while the map stayed clear. Now each `FeedStatus` carries
  `max_age_s` (the limit the server applied) and `limit_text`. The bar judges with
  `max_age_s`, clamped to its own ceiling (`maxAllowedAgeSeconds`: 576 s traffic, 900 s
  otherwise), so the server can never make the bar looser than that. A missing or unusable
  value falls back to the strict live limit. The chip tooltip shows `limit_text` (rule 9).
  The server's `stale` flag still turns a chip red on its own.

## Consequences
- In replay a whole 5-min interval plus a 60 s margin stays clear of false traffic reds, for
  any snapshot age up to 216 s. A dead worker or a dead recording still turns traffic red,
  after at most 576 s instead of 360 s, and only in replay.
- Live mode is unchanged at 360 s.
- Replay and live judge traffic freshness differently. The UI must show the limit's source
  (the hit message carries it) so a judge can see why.
- If the demo day is re-recorded with credentials (60 s or 21.6 s snapshots), the allowance
  could be lowered to match. It must never be removed while anonymous recordings are used.
- `REPLAY_MAX_GAP_TRAFFIC` (300 s, the gap the replay source treats as an outage) is unchanged.
