---
name: safety-audit
description: Audit the whole SkyCheck repo against the 10 safety rules in AGENTS.md and the README's Responsible AI checklist, and run the safe-default and injection checks live. Use it before the demo, before a deploy, or when someone asks "are we safe / judge-ready?".
---

# /safety-audit

1. Run the `safety-reviewer` subagent on the **whole** safety path (`core/`, `llm/`, `cycle.py`, `contracts.py`, `store/` decisions, and the decision UI in `apps/web`), not only a diff.
2. Run the live checks in replay mode on the demo day:
   - **Safe defaults:** for each feed, call `POST /internal/feeds/{name}/disable`, run one cycle, and check that every affected segment is red `NO_DATA` (or traffic yellow for a coverage gap). Re-enable the feed afterwards.
   - **Injection:** `uv run python -m evals.run injection`. It must report 0/10 changed.
   - **Briefing:** `uv run python -m evals.run briefing`. It must report 100% tagged and 0 wrong numbers.
   - **Override:** an approve on red without a different supervisor must be rejected by the API, not only hidden in the UI.
3. Go through each row of the README's **Responsible AI** table and give evidence for it: file:line, test name, or a screenshot.
4. Check `core/thresholds.py`. List every threshold whose source is `CONFIRM` or `TEAM DEMO SETTING` and check that the UI labels it.
5. Scan for secrets: `git log -p | grep -iE "api[_-]?key|secret|BEGIN PRIVATE"`. Check that `.env` is not tracked.

Output a pass/fail table with evidence, then the list of fixes in priority order. Do not fix anything unless you are asked to.
