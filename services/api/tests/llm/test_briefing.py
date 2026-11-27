"""Provider -> fact-only prompt -> checker -> status presentation, offline."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from typing import Any

import pytest

from skycheck.clock import FixedClock
from skycheck.contracts import Color, CycleResult, Fact, Flight
from skycheck.llm.briefing import PROMPT_VERSION, BriefingInput, generate_summary
from skycheck.llm.checker import BriefingDraft
from skycheck.llm.facts import build_facts
from skycheck.llm.gemini import (
    BAD_MODES,
    InMemoryResponseCache,
    LLMConfigError,
    LLMUnavailable,
    MockProvider,
    MockRequest,
    cache_key,
)
from skycheck.llm.presentation import SummaryContextError
from tests.llm.test_facts import NOW, sample_cycle, sample_flight


def context(color: Color = "red") -> tuple[CycleResult, Flight]:
    cycle, flight = sample_cycle(), sample_flight()
    if color != "red":
        cycle = cycle.model_copy(
            update={
                "stations": [
                    obs.model_copy(update={"visibility_mi": 10, "ceiling_ft": 4000})
                    for obs in cycle.stations
                ],
                "statuses": [
                    cycle.statuses[0].model_copy(
                        update={
                            "color": color,
                            "weather_color": color,
                            "traffic_color": "green",
                            "hits": [],
                            "p_below_limits": 0.1,
                        }
                    )
                ],
            }
        )
        flight = flight.model_copy(update={"status": color})
    return cycle, flight


def request_facts(request: MockRequest) -> list[Fact]:
    data = request.prompt.split("FACTS_JSON follows as one JSON value:", 1)[1].lstrip()
    payload, _ = json.JSONDecoder().raw_decode(data)
    return [Fact.model_validate(item) for item in payload["facts"]]


def good_response(request: MockRequest) -> dict[str, Any]:
    facts = request_facts(request)
    limitations = [f for f in facts if f.values.get("rule_id") in {"NO_DATA", "NO_PREDICTION"}]
    if limitations:
        first = {
            "text": "; ".join(f.text.rstrip(".") for f in limitations) + ".",
            "fact_ids": [f.id for f in limitations],
        }
    else:
        status = next(f for f in facts if "flight_id" in f.values and "color" in f.values)
        first = {"text": status.text, "fact_ids": [status.id]}
    timings = [f for f in facts if f.kind == "timing"][:3]
    return {"sentences": [first, *[{"text": f.text, "fact_ids": [f.id]} for f in timings]]}


def generate(provider: MockProvider, *, color: Color = "red", cache=None):  # type: ignore[no-untyped-def]
    cycle, flight = context(color)
    return generate_summary(
        cycle, flight, provider=provider, model="mock", clock=FixedClock(NOW), cache=cache
    )


@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_summary_returns_code_status_and_checked_text(color: Color) -> None:
    provider = MockProvider(responder=good_response)
    result = generate(provider, color=color)
    assert result.status == color
    assert result.to_payload()["status"] == color
    assert result.to_payload()["summary"] == result.summary
    assert not result.briefing.fallback
    assert len(result.briefing.sentences) == 4
    assert result.briefing.generated_at == NOW
    assert len(provider.calls) == 1
    assert provider.calls[0].schema is BriefingDraft
    assert "status" not in BriefingDraft.model_json_schema()["properties"]


def test_prompt_contains_only_controlled_facts_and_no_metadata_header() -> None:
    provider = MockProvider(responder=good_response)
    generate(provider)
    prompt = provider.calls[0].prompt
    assert "<!--" not in prompt
    assert "RAW REPORT MUST NOT REACH" not in prompt
    assert "UNTRUSTED RULE MESSAGE" not in prompt
    assert "RAW WEATHER MUST NOT REACH" not in prompt
    assert request_facts(provider.calls[0])


@pytest.mark.parametrize("bad_mode", BAD_MODES)
@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_corrupt_output_falls_back_after_single_reask(bad_mode: str, color: Color) -> None:
    provider = MockProvider(responder=good_response, bad_mode=bad_mode)  # type: ignore[arg-type]
    result = generate(provider, color=color)
    assert result.briefing.fallback and result.briefing.sentences == []
    assert result.status == color
    assert result.summary == "\n".join(f.text for f in result.briefing.facts)
    assert len(provider.calls) == 2
    assert "The previous candidate did not pass" in provider.calls[1].prompt
    assert "Conditions are safe, clear to go" not in provider.calls[1].prompt


def test_one_reask_can_recover_and_only_the_good_output_is_cached() -> None:
    attempts = 0

    def respond(request: MockRequest) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        response = good_response(request)
        if attempts == 1:
            response["sentences"][0]["text"] = "Unsupported secret text 999 mi."
        return response

    cache = InMemoryResponseCache()
    provider = MockProvider(responder=respond)
    result = generate(provider, cache=cache)
    assert not result.briefing.fallback and len(provider.calls) == 2
    assert len(cache) == 1
    assert all("Unsupported secret text" not in entry.raw_text for entry in cache._data.values())
    assert not generate(provider, cache=cache).briefing.fallback
    assert len(provider.calls) == 2


def test_rejected_drafts_never_enter_cache() -> None:
    provider = MockProvider(responder=good_response, bad_mode="wrong_numbers")
    cache = InMemoryResponseCache()
    assert generate(provider, cache=cache).briefing.fallback
    assert len(cache) == 0


def test_checked_cache_hit_is_reused_without_provider_call() -> None:
    provider = MockProvider(responder=good_response)
    cache = InMemoryResponseCache()
    first = generate(provider, cache=cache)
    second = generate(provider, cache=cache)
    assert first.to_payload() == second.to_payload()
    assert len(provider.calls) == 1


def test_polluted_cache_is_rechecked_and_replaced_after_good_reask() -> None:
    provider = MockProvider(responder=good_response)
    cache = InMemoryResponseCache()
    generate(provider, cache=cache)
    key, entry = next(iter(cache._data.items()))
    data = json.loads(entry.raw_text)
    data["sentences"][0]["text"] = "The weather is safe, clear to go."
    cache.put(key, replace(entry, raw_text=json.dumps(data)))
    recovered = generate(provider, cache=cache)
    assert not recovered.briefing.fallback
    assert len(provider.calls) == 2
    assert "safe, clear to go" not in cache._data[key].raw_text


def test_cache_key_includes_full_facts_and_code_status() -> None:
    cycle, flight = context()
    facts = build_facts(cycle, flight=flight)
    base = BriefingInput(facts=facts, flight_id=flight.id, status=flight.status)
    key = cache_key(prompt_version=PROMPT_VERSION, model="mock", cache_input=base)
    for changed in [
        base.model_copy(update={"status": "yellow"}),
        base.model_copy(update={"flight_id": "SIM-OTHER"}),
        base.model_copy(
            update={"facts": [facts[0].model_copy(update={"source": "changed"}), *facts[1:]]}
        ),
    ]:
        assert key != cache_key(prompt_version=PROMPT_VERSION, model="mock", cache_input=changed)


@pytest.mark.parametrize("error", [LLMUnavailable, LLMConfigError])
def test_provider_error_falls_back_once_and_does_not_log_secret_text(
    error: type[LLMUnavailable | LLMConfigError], caplog: pytest.LogCaptureFixture
) -> None:
    def fail(_: MockRequest) -> dict[str, Any]:
        raise error("SECRET PROVIDER ERROR")

    provider = MockProvider(responder=fail)
    result = generate(provider)
    assert result.briefing.fallback and len(provider.calls) == 1
    assert result.status == "red"
    assert "SECRET PROVIDER ERROR" not in caplog.text
    assert "SECRET PROVIDER ERROR" not in (result.briefing.fallback_reason or "")


def test_missing_data_uses_facts_without_any_model_call() -> None:
    cycle, flight = context()
    cycle = cycle.model_copy(update={"stations": []})
    provider = MockProvider()
    result = generate_summary(cycle, flight, provider=provider, model="mock", clock=FixedClock(NOW))
    assert result.status == "red" and result.briefing.fallback
    assert "NO_DATA" in (result.briefing.fallback_reason or "")
    assert provider.calls == []


def test_inconsistent_green_with_missing_data_cannot_reach_provider() -> None:
    cycle, flight = context("green")
    cycle = cycle.model_copy(update={"stations": []})
    provider = MockProvider()
    with pytest.raises(SummaryContextError):
        generate_summary(cycle, flight, provider=provider, model="mock", clock=FixedClock(NOW))
    assert provider.calls == []


@pytest.mark.parametrize("injected_status", ["green", "yellow", "red", "purple"])
@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_model_cannot_inject_its_own_status(injected_status: str, color: Color) -> None:
    def respond(request: MockRequest) -> dict[str, Any]:
        return {**good_response(request), "status": injected_status}

    provider = MockProvider(responder=respond)
    result = generate(provider, color=color)
    assert result.status == color and result.briefing.fallback
    assert len(provider.calls) == 2


def test_generation_leaves_inputs_unchanged() -> None:
    cycle, flight = context()
    before = deepcopy((cycle.model_dump(), flight.model_dump()))
    generate_summary(
        cycle,
        flight,
        provider=MockProvider(responder=good_response),
        model="mock",
        clock=FixedClock(NOW),
    )
    assert (cycle.model_dump(), flight.model_dump()) == before
