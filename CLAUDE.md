# CLAUDE.md

@AGENTS.md

## Claude Code specifics

- **Lane subagents** are in `.claude/agents/`: `frontend-builder`, `data-engineer`, `ml-engineer`, `llm-safety-engineer` and `gcp-infra`. Give each one a focused task inside its lane, together with the milestone's acceptance criteria. Run independent lanes in parallel, each in its own git worktree (`isolation: "worktree"`).
- **`safety-reviewer`** is a read-only subagent. Run it on every diff that touches `core/`, `llm/`, `contracts.py`, decisions or thresholds, and before every merge to `main`. Fix what it finds before you commit.
- **Skills:** `/milestone <id>` runs a build-plan milestone end to end (plan → fan out to lanes → verify → commit at checkpoints). `/safety-audit` checks the whole repo against the 10 safety rules and the Responsible AI table.
- Built-in helpers worth using: `/code-review` on a branch before opening the PR, `/simplify` after a feature works, `/security-review` before the first deploy, and the `run` skill to start the app and check a flow in the browser.
- Ask before running anything in `infra/` that creates GCP resources or costs money.
