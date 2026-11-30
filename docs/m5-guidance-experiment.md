# M5 guidance experiment: protocol declared before scoring

Date: 2026-11-29. This follow-up investigates an existing aviation forecast
instead of treating observation-only XGBoost as a complete weather model.

The previous 2026 test period has been inspected and cannot be reused as an
untouched qualification set. The new experiment uses earlier, previously unused
history and preserves chronological fitting: train 2022-11-01 to 2023-11-01,
calibrate on the first half of validation, select on its second half ending
2024-05-01, and score the untouched 2024-05-01 to 2024-11-01 summer test once.
All dates are UTC and partition ends exclusive. No selected demo day belongs
to this test. The existing purging and unknown-target exclusions remain.

The candidate is the existing fixed three-configuration XGBoost grid with
shared observation features plus archived NOAA LAMP guidance. No test-driven
threshold search is permitted. The existing >0.30 comparator, 25% prototype
false-alarm cap, persistence/climatology baselines and per-lead release gates
remain unchanged. Missing LAMP remains explicit optional evidence, with all
otherwise eligible stations retained. The 40-minute lead stays held out of
training and candidate selection.

Also score a matched observation-only ablation using the identical new dates,
rows and original fixed candidate grid. This diagnoses the value of LAMP; it
does not select an alternative based on test performance. Comparisons with the
old 2026 score alone would confound guidance changes with different seasons.
For this follow-up to count as successful and be pushed, the guided candidate
must additionally have strictly lower future missed-danger rate and no worse
Brier score than that matched observation-only ablation on identical test rows.
These conditions are declared before inspecting either test's quality scores.
Runtime may emit a LAMP-model probability only when valid guidance is available;
missing guidance gives `NO_PREDICTION` through the existing adapter. Training and
the all-row comparison retain missing guidance explicitly. Report available and
missing subgroup metrics/coverage separately, and require the existing release
gates on the available subgroup too. Do not silently enable an unqualified
observation-only fallback after an aggregate pass.

LAMP category encodings are features, not numeric feet/miles or fabricated
probabilities. Use the forecasts bracketing the requested ETA from one as-of
cycle. IEM retains only 00/06/12/18 cycles and truncates the bulletin minute.
Use nominal runtime +90 minutes as a conservative retrospective availability
assumption (30 minutes restored plus an allowance). This is not proof of receipt.
Reject future or older-than-eight-hour cycles, and count missing coverage.

Only a candidate passing all existing gates, regression tests and independent
safety review may be pushed as a successful improvement. Failure is recorded
locally and the prior disabled model remains unchanged remotely. Passing the
prototype gate would not establish operational aviation safety or complete the
pending worker/frontend/cloud integration.

Subsequent publication instruction: after the experiment failed, the user
explicitly requested pushing it for review. That authorizes publication of the
failed research branch, not changing the protocol, claiming success or enabling
the rejected model. The original pre-score criteria above remain unchanged.
