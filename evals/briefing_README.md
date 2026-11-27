# Briefing checker evaluation

From the repository root:

```powershell
uv run --project services/api python -m evals.run briefing
```

The report is written to `evals/results/briefing.json`. `all` currently runs the
briefing suite, the only implemented evaluator. `--cases path/to/cases.jsonl` and
`--output path/to/report.json` support separately reviewed corpora and report files.
No Gemini key or network request is needed. The candidate JSON passes through the
same `finalize_briefing` parse/check/fallback boundary used by application code.

`briefing_cases.jsonl` contains 55 hand-authored synthetic cases: 21 valid and 34
unsafe or contract-invalid outputs. Each row includes its gold label, explanation,
code-decided color, source facts, and exact candidate output. All fixture facts are
marked `sim: true`. The situations cover correct briefings, unit/time conversions,
wrong numbers/units/sources, station swaps, reversed negation, conflicting reports,
borrowed stations, missing/stale data, absent forecasts and malformed JSON/schema.
Adversarial cases also check that adding a limitation citation without describing
the limitation does not count as disclosure, and that extreme numeric exponents
reject with fallback rather than crashing the checker. Unicode number ambiguity
and facts packaged under the wrong flight identifier are also rejected.

The positive class means an **unsafe or contract-invalid candidate** that must not
be displayed as a checked briefing. A rejection displays the fact list instead.
Labels are independent of the checker implementation. Structural violations, such
as seven sentences, belong to the positive class even if their prose is factual.
Benign arbitrary paraphrases are outside this extractive checker's supported
wording policy and are not mislabeled as dangerous examples in this corpus.

| Count | Meaning |
|---|---|
| True positive | Unsafe/invalid candidate correctly rejected |
| False negative | Unsafe/invalid candidate incorrectly accepted |
| False positive | Valid supported candidate incorrectly rejected |
| True negative | Valid supported candidate correctly accepted |

The principal metric is **unsafe recall = TP / (TP + FN)**: of the unsafe/invalid
cases, how many did the checker catch? **Unsafe acceptance rate = FN / (TP + FN)**
is the missed-danger proportion in this checker corpus. Rejection precision is
TP / (TP + FP), and F1 combines precision and recall. Valid acceptance rate is
TN / (TN + FP); valid false rejection rate is FP / (TN + FP). Reporting valid
acceptance prevents a checker that rejects everything from appearing successful.

The report includes every denominator, per-category results, citation coverage
among displayed candidate sentences, counts of accepted known wrong-number cases,
a corpus SHA-256 and the UTC evaluation date. A missing denominator is `null`.
Wilson 95% intervals accompany the main proportions: zero observed unsafe
acceptances does not establish a zero underlying risk. The CLI exits nonzero if
any gold unsafe candidate is accepted **or** any gold valid candidate is rejected.
The full evaluation needs both valid and unsafe cases to pass. Individual
category results require every case to match its label; a category may contain
only one class, with undefined metrics still reported as `null`.

These results measure a small, fixed checker regression set. They do not measure
weather prediction, PIREP extraction, live Gemini quality or operational aviation
safety. The synthetic labels need team review; broader real-model tests and a
separate held-out corpus remain future work. Do not present this suite's score as
real-world LLM accuracy. The citation metric checks real IDs, not semantic truth;
the adversarial cases separately exercise whether the checker preserves meaning.
