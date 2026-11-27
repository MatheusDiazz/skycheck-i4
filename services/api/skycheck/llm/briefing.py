"""Fact-only summary generation, checked caching, and bounded content recovery.

This service is usable with the existing Gemini wrapper or MockProvider. Its
status is attached by code through ``present_briefing``; the LLM response schema
contains sentences only. No flight approval or safety color is derived here.
Stored cycles must be re-aged by their reader before calling this service.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from skycheck.clock import Clock
from skycheck.contracts import Briefing, Color, CycleResult, Fact, Flight
from skycheck.hashing import canonical_json
from skycheck.llm.checker import BriefingDraft, finalize_briefing
from skycheck.llm.facts import build_facts
from skycheck.llm.gemini import (
    CachedLLM,
    LLMError,
    LLMOutputInvalid,
    LLMProvider,
    LLMResult,
    ResponseCache,
    cache_key,
)
from skycheck.llm.presentation import (
    SummaryPresentation,
    present_briefing,
    validate_summary_context,
)

log = logging.getLogger("skycheck.llm.briefing")
PROMPT_VERSION = "briefing.v1"
MAX_DRAFT_ATTEMPTS = 2
_PROMPT_PATH = Path(__file__).with_name("prompts") / f"{PROMPT_VERSION}.md"
_REASK = (
    "The previous candidate did not pass the deterministic checker. Select complete "
    "fact clauses exactly, include all limitations in text, and follow the schema."
)


class BriefingInput(BaseModel):
    """Cache identity, including context never delegated to the language model."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    facts: list[Fact]
    flight_id: str
    status: Color


class _FactList(BaseModel):
    facts: list[Fact]


def _prompt(facts: list[Fact]) -> str:
    source = _PROMPT_PATH.read_text(encoding="utf-8")
    if not source.startswith("<!--") or "-->" not in source:
        raise ValueError("briefing prompt is missing its metadata header")
    body = source.split("-->", 1)[1].strip()
    return f"{body}\n{canonical_json(_FactList(facts=facts))}"


def _fallback(
    facts: list[Fact], *, flight: Flight, clock: Clock, model: str, code: str
) -> SummaryPresentation:
    log.warning("llm.briefing_fallback code=%s", code)
    briefing = Briefing(
        flight_id=flight.id,
        generated_at=clock.now(),
        sentences=[],
        facts=facts,
        fallback=True,
        fallback_reason=f"Showing raw facts (briefing failed check: {code})",
        model=model,
    )
    return present_briefing(briefing, flight=flight)


def generate_summary(
    cycle: CycleResult,
    flight: Flight,
    *,
    provider: LLMProvider,
    model: str,
    clock: Clock,
    cache: ResponseCache | None = None,
) -> SummaryPresentation:
    """Generate checked prose and attach the supplied code-calculated status.

    A missing-data context immediately displays facts, without a model request.
    Invalid model output permits one content re-ask. Availability/configuration
    errors do not re-ask: the existing provider has its own bounded send budget.
    Successful cache hits pass the same checker again. Only checked results are
    stored; a rejected cache entry is bypassed for the one content re-ask.
    """
    facts = build_facts(cycle, flight=flight)
    validate_summary_context(facts, flight=flight)
    if any(
        fact.values.get("rule_id") == "NO_DATA"
        or (
            fact.values.get("data_state") == "unavailable"
            and fact.values.get("rule_id") != "NO_PREDICTION"
        )
        for fact in facts
    ):
        return _fallback(facts, flight=flight, clock=clock, model=model, code="NO_DATA")

    cache_input = BriefingInput(facts=facts, flight_id=flight.id, status=flight.status)
    prompt = _prompt(facts)
    llm = CachedLLM(provider, cache) if cache is not None else None
    key = cache_key(prompt_version=PROMPT_VERSION, model=model, cache_input=cache_input)
    last_briefing: Briefing | None = None
    for attempt in range(MAX_DRAFT_ATTEMPTS):
        candidate_prompt = prompt if attempt == 0 else f"{prompt}\n\n{_REASK}"
        try:
            result: LLMResult[BriefingDraft]
            if attempt == 0 and llm is not None:
                result = llm.generate(
                    prompt=candidate_prompt,
                    schema=BriefingDraft,
                    model=model,
                    prompt_version=PROMPT_VERSION,
                    cache_input=cache_input,
                )
            else:
                result = provider.generate_structured(
                    prompt=candidate_prompt,
                    schema=BriefingDraft,
                    model=model,
                    prompt_version=PROMPT_VERSION,
                )
                result = replace(result, cache_key=key)
        except LLMOutputInvalid:
            # Do not log, cache, or repeat the rejected response text.
            log.warning("llm.briefing_output_invalid attempt=%s", attempt + 1)
            continue
        except LLMError:
            return _fallback(facts, flight=flight, clock=clock, model=model, code="LLM_UNAVAILABLE")
        last_briefing = finalize_briefing(
            result.parsed,
            facts=facts,
            color=flight.status,
            flight_id=flight.id,
            clock=clock,
            model=result.model,
        )
        if not last_briefing.fallback:
            if llm is not None:
                llm.mark_passed(result)
            return present_briefing(last_briefing, flight=flight)
    if last_briefing is not None:
        return present_briefing(last_briefing, flight=flight)
    return _fallback(facts, flight=flight, clock=clock, model=model, code="INVALID_SCHEMA")
