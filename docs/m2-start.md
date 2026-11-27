# M2 starting point, per lane

M1 is merged. Everyone starts here. The full acceptance criteria are in `docs/build-plan.md` under **M2**. All M2 work collects on the milestone branch **`m2/weather-colors`**. M2 is done when all its boxes are ticked there and that branch is squash-merged into `main`.

**First, everyone:**
1. Read `README.md`, then `AGENTS.md` (§1 safety rules), then the M2 section of `docs/build-plan.md`.
2. `cd services/api && uv sync && uv run pytest -m "not network"` and `cd apps/web && pnpm install && pnpm dev`.
3. Make your lane branch from the milestone branch: `git fetch origin && git checkout -b <lane>/m2-<slug> origin/m2/weather-colors`. Tell your agent: *"Read AGENTS.md and do my M2 slice from docs/m2-start.md."*
4. When your slice is ready, push it (`git push -u origin <lane>/m2-<slug>`) and open the PR **into the milestone branch**: `gh pr create --base m2/weather-colors`. Never open a lane PR into `main`.

---

## DATA + infra (owns `ingest/`, `cycle.py`, `contracts.py`)
- **Start in:** `skycheck/ingest/aviationweather.py`, `skycheck/cycle.py`
- **Build:** `core/freshness.py`. A METAR older than 90 min, a missing station, or missing/`M` visibility or sky fields gives `NO_DATA` (red). One stale station on a segment makes the whole segment red.
- **Also:** the M0 and M1 review items in the build plan. The main one: `/api/corridor` serves every segment as red `NO_DATA` when the stored result is too old.
- **Then:** wire `rules.py` into the cycle so that `SegmentStatus.color` comes from code.

## MODELS (owns `rules.py` and `thresholds.py` for M2)
- **Start in:** `skycheck/core/thresholds.py` (it exists already)
- **Build:** `core/rules.py`, which follows the README color table exactly. `combine()` takes the max severity, and every hit has a message like *"visibility 2 mi, minimum 3 mi"*. Also `core/geo.py` for "thunderstorm within 20 mi".
- **Also:** `Threshold.source` becomes a `Literal` of the allowed labels.
- **Tests:** one row per color-table case, including boundaries (exactly 3 mi, exactly 1,000 ft). A Hypothesis test that adding any AI hit never lowers severity.
- **Agree with DATA** on how `freshness.py` hands its hits to `rules.py`.

## FE (owns `apps/web/`)
- **Start in:** `apps/web/src/components/CorridorMap.tsx`
- **Build:** color each segment from `GET /api/corridor`. Clicking a segment opens a **Segment detail** panel with the rules that fired, the raw reports (`GET /api/raw/{ref}`), the station list and a *borrowed station* flag for SunTrax. When there is no forecast yet, show "no forecast model yet".
- **Tests:** Vitest for the panel logic, and one Playwright test for clicking a segment.
- Types come from `pnpm gen:api`. Never hand-write them.

## LLM & safety (owns `llm/`)
- M2 has no LLM work, so **work ahead on M4** on your own branch (`llm/m4-…`). When the M4 milestone branch exists, move your work onto it and PR into it.
- **Start in:** `skycheck/llm/gemini.py` (it exists, with a MockProvider)
- **Build:** `llm/facts.py` (turns a cycle's results into id-tagged `Fact`s) and `llm/checker.py` (safety rule 4: 4–6 sentences, every sentence cites a real fact id, every number matches a cited fact, no "safe" wording on red).
- **Tests:** a checker test for each way it can fail. Keep `LLM_PROVIDER=mock`, so you don't need an API key yet.

---

**Shared rules:** don't edit `contracts.py` yourself. Ask DATA for a `contract:` PR. Any PR that touches `core/`, `llm/` or contracts gets the `safety-reviewer` before it merges. Lane PRs merge into `m2/weather-colors`. Only the repo owner merges `m2/weather-colors` into `main`.
