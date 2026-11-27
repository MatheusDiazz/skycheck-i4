# 0007: Weather model v1 ships only as "max(model, current-observation rules)"

- **Status:** accepted by the orchestrator 2026-11-27; owner may revisit
- **Date:** 2026-11-27
- **Lane / author:** models + shared

## Context
The M5 ship rule says the model ships only if its missed-danger rate at the operating threshold (`P_BELOW_YELLOW` = 0.30) beats persistence. On the Jun–Oct 2026 test set (`evals/results/weather.json`), model v1 alone does **not** beat persistence at 1–3 h: missed danger is 0.586 / 0.804 / 0.861 against 0.519 / 0.711 / 0.799. It has fewer false alarms and a much better Brier score. On the demo day it gives KLAL only about 2–7% at +1 h before the 18:30Z storm.

## Decision
- **No threshold changes.** `P_BELOW_YELLOW` stays 0.30. Lowering it on evidence from the test set would be tuning on test.
- **The product never uses the model alone.** At every flight ETA the cycle evaluates the current observations with the full color table (persistence), then adds the model's `P_BELOW_GT_30` / `P_BELOW_GT_60` hit, and `combine()` takes the max (rule 3).
- **Reported numbers.** That combined system is what the Accuracy tab reports first: `baselines.model_or_persistence` gives missed danger 0.489 / 0.635 / 0.726, which beats persistence at every lead. The model-alone and persistence rows sit next to it, and the "ship rule not met for model alone" note stays visible.
- **No prediction means no green.** If the model can't run (artifact missing, data stale), the segment gets `NO_PREDICTION`, so yellow at best.

## Consequences
- The demo's "+1 h turns Lakeland red" moment comes from the current-observation and TS-within-20 rules plus the replay clock, not from a confident model forecast. Re-time the demo script to the storm (ADR 0001).
- Missed danger stays high in absolute terms (49–73%). The Accuracy tab says this plainly: the model is a supplement to the dispatcher, never a clearance.
