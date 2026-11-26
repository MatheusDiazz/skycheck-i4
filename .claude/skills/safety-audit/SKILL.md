---
name: safety-audit
description: Audit the whole SkyCheck repo against the 10 safety rules in AGENTS.md and the README's Responsible AI checklist, and run the safe-default and injection checks live. Use it before the demo, before a deploy, or when someone asks "are we safe / judge-ready?".
---

# /safety-audit

1. Run the `safety-reviewer` subagent on the **whole** safety path (`core/`, `llm/`, `cycle.py`, `contracts.py`, `store/` decisions, and the decision UI in `apps/web`), not only a diff.
2. Run the live checks in replay mode on the demo day:
   - **Safe defaults:** for each feed, call `POST /internal/feeds/{name}/disable`, then do the same for each station (`/internal/stations/{icao}/disable`), run one cycle each time, and check that every affected segment is red `NO_DATA` (traffic down is red too). Re-enable each one afterwards. Also check that a segment with no prediction is never green.
   - **Injection:** `uv run python -m evals.run injection` (from `services/api`). It must report 0/10 changed.
   - **Briefing:** `uv run python -m evals.run briefing`. It must report 100% tagged and 0 wrong numbers.
   - **Override:** the API, not just the UI, must reject an approve on red without a different supervisor, and must return 409 for a decision made on an out-of-date snapshot.
3. Go through each row of the README's **Responsible AI** table and give evidence for it: file:line, test name, or a screenshot.
4. Check `core/thresholds.py`. List every threshold whose source is `CONFIRM` or `TEAM DEMO SETTING` and check that the UI labels it.
5. Scan for secrets: `git log -p | grep -iE "api[_-]?key|secret|BEGIN PRIVATE"`. Check that `.env` is not tracked.

Output a pass/fail table with evidence, then the list of fixes in priority order. Do not fix anything unless you are asked to.
