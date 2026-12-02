---
name: milestone
description: Implement and verify a SkyCheck milestone in the current checkout. Use when asked to start or finish an M0–M10 milestone.
argument-hint: <milestone id, e.g. M2>
---

# /milestone $ARGUMENTS

1. Read AGENTS.md and the requested milestone in docs/build-plan.md. Check git status and identify the open criteria that block the demo.
2. Implement and test the smallest end-to-end flow that meets those criteria. Update the API and generated web types together when a contract changes.
3. Run the checks in AGENTS.md and exercise the user flow in local replay. Run the required safety review for changes to the safety path and fix any blockers.
4. Tick verified criteria in docs/build-plan.md, commit the work on the current branch, and report the verification and any remaining blockers.
