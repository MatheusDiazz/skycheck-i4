# 0003: Check briefing claims against code-generated fact clauses

- **Status:** accepted for the M4 foundation; team review before integration
- **Date:** 2026-11-27
- **Lane / author:** LLM and safety / Alec

## Context

Safety rule 4 requires citations, correct numbers, status-consistent wording and
fallback on failure. A citation and a matching number alone cannot establish a
claim: a model can swap the station or add a negation while retaining both.
M2's lane instructions assign the LLM lane the M4 fact builder and checker early.

## Decision

`build_facts` uses controlled templates over typed cycle fields. It preserves
source references, UTC observation times, exact numeric values and SIM labels.
Raw reports, weather strings, feed errors and arbitrary rule messages are excluded.
IDs hash the full fact content using the shared snapshot hashing utility.
Missing observations are explicit facts, with their weather measurements withheld.
Callers must re-age stored cycles before building facts.

`BriefingDraft` is a private LLM output schema, without shared contract changes.
The checker validates 4–6 sentences and existing, unique citations. Each displayed
clause must match a cited fact after case, punctuation, article/copula and exact
unit normalization. Station, metric, negation and word order remain significant.
Semicolons can group complete fact clauses. Unrestricted paraphrases fall back.
Missing-data/forecast limitations must actually appear in matched text; attaching
an unused citation cannot satisfy disclosure. Operational advice is rejected.

Numbers are compared in code after unit normalization, with an absolute tolerance
of 0.000001 of the normalized unit (meters, meters/second, seconds, probability or
degrees). This only accommodates representation noise; approximate conversions
and model rounding are rejected. Numeric representations are bounded and ambiguous
Unicode numerals fail closed. Times use UTC HH:MM, HH:MMZ/UTC or HHMMZ; local times
must be formatted by application code. Numeric text preserves source precision.

`finalize_briefing` reparses the output, runs the checker, verifies the flight
context, and produces the existing `Briefing` contract. Any failure removes the
candidate sentences, preserves facts, and records a visible fallback reason.
It makes no network calls and performs no retries. The briefing service may
re-ask once and applies this same guard to every response and cache hit.

## Consequences

These guards are conservative and may reject valid paraphrases. The M4 prompt
must select/group code-generated clauses or use the fact-list fallback; this is
not a general natural-language truth detector. The current `CycleResult` cannot
supply validated PIREP content, traffic tracks or raw TAF/CWA/G-AIRMET evidence,
so only feed availability is represented for those until upstream contracts grow.
The briefing writer now uses that bounded flow and a versioned fact-only prompt.
An internal presentation adapter adds the code-owned green/yellow/red `status`
and displayed `summary`; no model field can set the status. Shared API/UI
integration and the decision flow remain M4 work, with contract promotion owned
by DATA. See `docs/llm-frontend-handoff.md`.

The offline checker evaluation reports confusion counts, unsafe recall,
precision/F1, unsafe acceptance, valid acceptance and Wilson intervals. Cases
include missing data, wrong sources/numbers/units, altered claims and malformed
output. This synthetic regression set is not a real-Gemini or weather-model
accuracy estimate; a separately reviewed held-out set remains necessary.

Two existing tests were made portable on Windows: infrastructure dry-runs select
Git Bash, and recording paths are compared using normalized relative paths.
