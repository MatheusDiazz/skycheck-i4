---
name: milestone
description: Run one SkyCheck build-plan milestone (M0–M10) end to end. It plans against the acceptance criteria, fans work out to the lane subagents in parallel worktrees, verifies, runs the safety review and commits at checkpoints. Use it when someone says "do M3", "start milestone 4", "/milestone M5" or similar.
argument-hint: <milestone id, e.g. M2> [lane filter, e.g. "frontend only"]
---

# /milestone $ARGUMENTS

You are running a SkyCheck build-plan milestone. Follow these steps in order.

## 1. Load context
- Read `AGENTS.md` (if it is not already in context) and the section for the milestone id (the first word of `$ARGUMENTS`, e.g. `M2`) in `docs/build-plan.md`. Any other words are a filter, such as which lane to run.
- **Milestone branch:** the work for this milestone lives on `m<N>/<slug>` (e.g. `m2/weather-colors`). If `git ls-remote --heads origin 'm<N>/*'` shows it, use it. Otherwise cut it from an up-to-date `origin/main` and push it (`git push -u origin m<N>/<slug>`). Lane branches are cut from it and their PRs target it, never `main` (AGENTS.md §8).
- Run `git status` and `git log --oneline -10`. Check that the previous milestone's demo path works on `main` (`uv run pytest -m "not network"` and `pnpm test`). If it is broken, fix that first; the plan forbids building on a broken base.

## 2. Plan
- List each **unticked acceptance criterion** and assign it to a lane: frontend-builder, data-engineer, ml-engineer, llm-safety-engineer or gcp-infra.
- Find any **contract changes** (`contracts.py`, API routes). Do those **first**, yourself, in one small `contract:` commit with the TS types regenerated. Parallel lanes depend on them.
- Find the steps that need a human: an unclear spec, a feed's terms, GCP resources, money. Ask about them now, in one message. Don't stop halfway through for them.

## 3. Fan out
- Start one lane subagent per lane that has work, **in parallel**, each with `isolation: "worktree"` and on branch `<lane>/<milestone>-<slug>` cut from the milestone branch. Each brief contains:
  - the exact criteria the lane owns;
  - the contract it codes against;
  - the files it must not touch;
  - "commit at each checkpoint; report the verification output".
- Don't split a single file between two agents. If two criteria touch the same file, give them to one agent.

## 4. Integrate and verify
- Merge each lane branch **into the milestone branch** when it reports done: push the lane branch and open its PR with `gh pr create --base m<N>/<slug>`, or merge it locally into the milestone branch and push. Then run everything: `uv run pytest -m "not network"`, ruff, mypy, `pnpm lint`, `pnpm typecheck`, `pnpm test`, and the Playwright flows for this milestone.
- Start the app (with the `run` skill or `pnpm dev` + uvicorn, in replay mode) and click through the milestone's user flow. Take a screenshot as evidence.
- Run the **`safety-reviewer`** subagent on `git diff main...m<N>/<slug>`. Fix every BLOCKING item and verify again.

## 5. Close
- Tick the criteria in `docs/build-plan.md`. Update the commands in `AGENTS.md` and `docs/data-sources.md` if they changed. Write an ADR for any decision made.
- Commit on the milestone branch (`docs: close <milestone id>`) and push it. Open **one** PR from the milestone branch into `main` with `gh pr create --base main --head m<N>/<slug>`. Don't merge it: the repo owner squash-merges it. The PR lists the criteria met, the verification evidence and the reviewer verdict.
- Report to the human: what was done, what was verified (with output), what is still open, and the next milestone.
