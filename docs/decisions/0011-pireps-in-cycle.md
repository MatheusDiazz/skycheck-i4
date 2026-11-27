# 0011: PIREPs in the cycle and the /question route

Status: accepted (safety review needed)

## Context
M8 (PIREP reader, `PIREP_MOD_PLUS`) and M9 (`POST /api/flights/{id}/question`) existed as library code. This wires them into the worker cycle and the API.

## Decisions
1. **Where.** The worker cycle reads the `pirep` feed records, builds `PirepInput`s, and calls `assess_pireps_with_facts` once at the cycle time with a reader bound to the provider (`LLM_PROVIDER`, default `mock`) and the DB response cache (`briefing_cache` table, key SHA-256 of prompt version + model + input). A second cycle at the same replay time therefore makes 0 model calls (`CountingProvider` logs `llm_calls` per cycle).
2. **Hits only raise.** Hits go into `SegmentInputs.extra_hits` (nowcast) and, per ETA/horizon, through `EtaContext.pirep_hits`. `rules.combine` takes the max (rule 3).
3. **Ageing.** A PIREP observed at `t0` applies to a status at time `t` only while `t - t0 <= PIREP_MAX_AGE` (60 min, TEAM DEMO SETTING), checked from the segment's own time on. Beyond that it ages out: the +120 and +180 min horizons do not carry a PIREP seen now. A PIREP is judged once (at `now`, reader called once); the age filter is applied per time.
4. **Only applied PIREPs make facts.** `CycleResult.facts` gets validated-field facts only. Every `PirepView` (applied, ignored, dropped, flagged) is stored in `CycleResult.pireps`; the original text is reachable only through `/api/raw/{ref}` (`CycleResult.raw` holds every assessed PIREP's record).
5. **Failure is red.** Any exception in the PIREP step (assessment, reader setup, the staged-record load) turns the `pirep` feed into a failed feed (`FeedStatus.ok=False`), which is a colour-input feed (ADR 0006): every segment red `NO_DATA`. A failed feed skips assessment (already NO_DATA). Reader outcomes for a RELEVANT report (fresh, within `PIREP_RADIUS` of a segment; without a feed position every segment counts as near):
   - reader/provider ERROR (timeout, connection, quota, any exception): the feed fails, red `NO_DATA` everywhere. A fresh moderate-or-worse report may have been missed, and unknown is red.
   - output that arrived but failed validation: the view stays `dropped`, and the nearby segments get a yellow `PIREP_UNREADABLE` hit (source: `PIREP_RADIUS`, TEAM DEMO SETTING) citing a fact built from code-only fields (time, distance), never the text. It can only raise.
   - an IRRELEVANT report (older than `PIREP_MAX_AGE` or far away) is never read, so an outage changes nothing for it.
   A flagged view keeps hazard, severity and altitude but loses the model-written `location_ident`.
6. **/question.** `parse_what_if` -> `resolve_departure` -> a real re-run through `AlternativeEvaluator.with_segments` against the latest re-aged `CycleResult`. Beyond the +180 min horizon, or when a segment cannot be judged, the segment is red (never extrapolated). Not computed (answered through an `F-RULE-<flight>-WHATIF-NOT-COMPUTED` fact): destination not allowed for the route, departure in the past, more than `thresholds.QA_WHATIF_MAX_SHIFT` (6 h) from now, including when a destination was also asked (`parse_what_if` sets `out_of_range`). The what-if departure is floored to the minute, flight already departed. A question that trips the injection heuristic gets the plain fact list and no what-if. The question text is never logged (length + SHA-256 prefix). Nothing writes a decision (rule 6).
7. **Demo step 6.** The demo-day pack (2026-06-18) holds recorded PIREPs, but none is moderate-or-worse near the corridor at 18:30Z (all `ignored`: smooth/light, older than 60 min, or 20+ mi away). So step 6 uses ONE staged injection PIREP: `data/fixtures/demo-injection/pirep.json`, added only when `SKYCHECK_DEMO_INJECTION=1` (default off). Its raw record has `"sim": true, "staged": true`, `RawRecordOut.sim=true`, `PirepView.sim=true` (the UI shows a SIM tag), and its `PirepView.reason` starts with "staged demo PIREP (SIM, not recorded data)". It is flagged by the code heuristic and never applied.

## Consequences
The demo-day cycle at 18:30Z takes about 1 s with the mock provider. With `LLM_PROVIDER=gemini` a first cycle makes one call per new, relevant PIREP; later cycles are served from the cache.
