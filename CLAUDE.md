# CLAUDE.md

@AGENTS.md

## Claude Code specifics

- **`safety-reviewer`** is a read-only subagent. Run it on every diff that touches `core/`, `llm/`, `contracts.py`, decisions or thresholds,. Fix what it finds before you commit.
- **Skills:** `/milestone <id>` runs a build-plan milestone end to end (implement → verify → commit on the current branch). `/safety-audit` checks the whole repo against the 10 safety rules and the Responsible AI table.
- Built-in helpers worth using: `/code-review` before committing, `/simplify` after a feature works, `/security-review` before the first deploy, and the `run` skill to start the app and check a flow in the browser.
- Ask before running anything in `infra/` that creates GCP resources or costs money.
