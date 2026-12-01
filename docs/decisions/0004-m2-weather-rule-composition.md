# 0004: Compose deterministic weather evidence with maximum severity

- **Status:** accepted for the M2 models contribution; team review before merge
- **Date:** 2026-11-28
- **Lane / author:** MODELS assistance / Alec

## Context

M2 assigns MODELS the weather rules, threshold labels and storm-distance helpers.
DATA owns freshness and worker integration. The LLM lane already has a separate
M4 contribution that consumes `SegmentStatus`, makes cited facts and returns the
code-calculated status beside a checked summary. The two lanes need a small,
explicit interface rather than duplicate colors or let a model choose severity.

## Decision

Use independent pure evidence evaluators and a max-severity reducer. Keep inputs
and outputs on the existing contracts. Explicitly distinguish missing hazard
coverage from a successful empty hazard set. Require a code traffic color and
retain `NO_PREDICTION` while no forecast exists. Defensively reject unusable
assigned observations even if a freshness adapter omitted its hits.

Use an explicit `data_at` evaluation epoch for observation age, distinct from
the `valid_at` time a future prediction/status describes. There are no implicit
clock or external-service dependencies in the core.

The geometry layer returns distances and rejects invalid inputs; it does not
assign colors. DATA must translate geometry errors, feed failures and pipeline
exceptions into red `NO_DATA` and wire statuses into the cycle.

The distance comparison includes an explicit conservative 0.000001 mi
`TEAM DEMO SETTING` numerical tolerance (about 1.6 mm). This prevents a storm at
the mathematical 20 mi boundary from appearing just outside it due to floating
arithmetic. The original 20 mi threshold/source remains, actual distances are
not biased, and the controlled rule message discloses the numerical allowance.
This is not an operational uncertainty buffer or an ellipsoidal accuracy claim.

## Consequences

Boundary and property tests can reproduce every result without network access.
The M4 summary service consumes the resulting evidence unchanged. Missing or
inconsistent inputs stay explicit and cannot fall through to green.

This does not train a forecast model or change thresholds into verified aviation
standards. M5/M7 remain responsible for real-data training, temporal evaluation,
missed-danger/false-alarm metrics and probabilistic calibration results. The M2
handoff and complete task mapping are in `docs/models-work-and-integration.md`.
