# M2 weather-rule regression evaluation

Run from the repository root:

```powershell
uv run --project services/api python -m evals.weather_rules
```

This writes `evals/results/weather_rules.json`; `--cases` and `--output` allow a
separately reviewed corpus or report destination. No network, API keys, model
training or recorded personal data is used. The injected evaluation clock supplies
the report date; the synthetic evidence uses a fixed UTC fixture time.

The corpus has 51 independently specified expected outcomes. It covers each color,
visibility/ceiling/probability boundaries, exact 90-minute freshness and 20-mile
storm boundaries, one stale station among fresh stations, failed feeds, missing
visibility/sky information, unknown hazard coverage, unknown predictions, and
conflicting weather/traffic severity. These are synthetic policy regression labels,
not a random or held-out sample of real weather outcomes.

The 3-by-3 confusion matrix has **expected status in rows** and **actual status in
columns**. The report includes exact status match, red recall, red precision,
red-as-green mistakes, all false-green mistakes, missing-prediction-as-green
mistakes, and any output less cautious than its expected label. It includes the
actual counts and denominators; undefined metrics are `null`.

- Red recall: correct red outputs / expected red cases.
- Red precision: correct red outputs / all predicted red outputs.
- False-green rate: non-green cases output as green / expected non-green cases.
- Missing-prediction-as-green rate: green outputs for absent/invalid input
  predictions / cases whose gold input prediction is absent or invalid. The
  denominator does not depend on how the rules normalize their output.

Rejecting everything as red cannot pass. The full suite must contain every class
and match every expected label. Category summaries can contain a single class and
still pass when every case matches. The CLI returns nonzero if the full suite fails.
Tests verify the metric formulas using an intentionally imperfect classifier,
including missed red cases and false alarms, rather than only checking perfect
scores. Input validation rejects invalid gold rows, duplicate IDs and empty corpora.

Every report records its corpus SHA-256 and evaluation date. Its scores establish
regression behavior on these cases only. **They are not weather-model recall or
forecast accuracy.** M5 still requires historical time-split testing, persistence
and climatology baselines, Brier score and reliability measurements by lead time.
