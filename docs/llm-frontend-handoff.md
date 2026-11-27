# Summary and status: M4 integration handoff

The LLM lane provides `skycheck.llm.briefing.generate_summary`. It accepts an
already re-aged `CycleResult`, the current code-evaluated `Flight`, a provider,
the configured model id, a `Clock`, and an optional response cache. It returns
an internal `SummaryPresentation`; `to_payload()` serializes the proposed
response additions together with all existing `Briefing` fields.

```python
result = generate_summary(
    cycle, flight, provider=provider, model=settings.gemini_model_briefing,
    clock=clock, cache=response_cache,
)
payload = result.to_payload()
# payload["summary"]: displayed explanation, or the plain facts on fallback
# payload["status"]: exactly "green", "yellow", or "red"
# payload["sentences"] / payload["facts"]: citations, sources and timestamps
# payload["fallback"] / payload["fallback_reason"]: briefing quality state
# payload["sim"]: True for the simulated flight
```

## Frontend behavior

Use `status` for the flight's color, icon and presentation. It is copied from
`Flight.status`, which is computed by the deterministic status pipeline. Gemini
returns cited sentences only. A model-supplied `status` is an invalid output and
cannot overwrite the code status.

Use `fallback` separately to show when the displayed summary is the raw fact
list. A failed briefing does not imply that weather changed; its status stays
the current code value. Missing or conflicting input data is rejected before
generation if the current flight color violates the missing-data rules. The
status pipeline/API must refresh that state and return its red `NO_DATA` result.

Do not infer a status from the prose, translate `fallback=False` into green, or
display discarded candidate sentences. The existing SIM tags and fixed prototype
banner still apply.

## Shared integration work

This contribution keeps its adapter internal. It does not modify shared HTTP
contracts or hand-write frontend types. DATA owns promoting `status: Color` and
`summary: str` into the response in `contracts.py`, wiring the M4 briefing route,
and regenerating the OpenAPI/TypeScript types in a `contract:` PR. FE then reads
that generated response type. Both additions belong beside the existing facts,
sentences and fallback metadata, so the UI can retain clickable citations.

The API must supply the latest flight status and a re-aged cycle, and handle
`SummaryContextError` / `FactBuildError` as an upstream input-state failure rather
than fabricating a green response. This branch does not add decision endpoints
or persistent decision/cycle/cache storage.

## Verification and remaining work

Offline tests cover all three statuses on accepted output and fact-list fallback,
model attempts to add a status, wrong-flight/context rejection, invalid numbers,
cache revalidation and bounded content retries. The 55-case checker regression
suite reports unsafe recall, precision/F1, false acceptance and valid acceptance;
see `evals/briefing_README.md`. These tests do not establish live Gemini quality.

No Gemini key is configured locally. A real-provider evaluation on separately
reviewed cases remains necessary before the demo. PIREP reading and its labeled
extraction/injection evals are the later M8 work.
