"""Response cache: key sensitivity, hit/miss, and only checker-passed results are stored."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel

from skycheck.llm.gemini import (
    CachedLLM,
    CacheEntry,
    InMemoryResponseCache,
    LLMResult,
    MockProvider,
    cache_key,
    canonical_json,
)

MODEL = "gemini-4-hydrogen"
FACTS = [{"id": "F-1", "values": {"visibility_mi": 2}, "text": "KLAL visibility 2 mi"}]


class Out(BaseModel):
    text: str


class Inp(BaseModel):
    """Stand-in for M4's typed BriefingInput (full fact list + segment colors)."""

    facts: list[dict[str, Any]]
    colors: dict[str, str] = {}


def _llm() -> tuple[CachedLLM, MockProvider, InMemoryResponseCache]:
    provider = MockProvider({("Out", "briefing.v1"): Out(text="hello")})
    cache = InMemoryResponseCache()
    return CachedLLM(provider, cache), provider, cache


def _gen(
    llm: CachedLLM,
    *,
    version: str = "briefing.v1",
    facts: list[dict[str, Any]] = FACTS,
    colors: dict[str, str] | None = None,
) -> LLMResult[Out]:
    return llm.generate(
        prompt="p",
        schema=Out,
        model=MODEL,
        prompt_version=version,
        cache_input=Inp(facts=facts, colors=colors or {}),
    )


def test_key_is_sha256_hex_and_stable() -> None:
    k = cache_key(prompt_version="briefing.v1", model=MODEL, cache_input=FACTS)
    assert len(k) == 64 and int(k, 16) >= 0
    assert k == cache_key(prompt_version="briefing.v1", model=MODEL, cache_input=FACTS)


def test_key_ignores_dict_order_but_not_content() -> None:
    a = {"b": 1, "a": [1, 2]}
    b = {"a": [1, 2], "b": 1}
    assert canonical_json(a) == canonical_json(b)
    base = cache_key(prompt_version="v1", model=MODEL, cache_input=a)
    assert base == cache_key(prompt_version="v1", model=MODEL, cache_input=b)
    assert base != cache_key(prompt_version="v1", model=MODEL, cache_input={"a": [2, 1], "b": 1})


def test_key_sensitive_to_version_model_and_input() -> None:
    base = cache_key(prompt_version="briefing.v1", model=MODEL, cache_input=FACTS)
    assert base != cache_key(prompt_version="briefing.v2", model=MODEL, cache_input=FACTS)
    assert base != cache_key(
        prompt_version="briefing.v1", model="gemini-3.5-flash-lite", cache_input=FACTS
    )
    changed = [{**FACTS[0], "values": {"visibility_mi": 3}}]
    assert base != cache_key(prompt_version="briefing.v1", model=MODEL, cache_input=changed)


def test_key_parts_cannot_collide_by_concatenation() -> None:
    assert cache_key(prompt_version="ab", model="c", cache_input=1) != cache_key(
        prompt_version="a", model="bc", cache_input=1
    )


def test_key_accepts_pydantic_and_datetimes() -> None:
    class F(BaseModel):
        at: datetime

    t = datetime(2025, 7, 14, 18, 53, tzinfo=UTC)
    assert cache_key(prompt_version="v", model=MODEL, cache_input=[F(at=t)]) == cache_key(
        prompt_version="v", model=MODEL, cache_input=[{"at": "2025-07-14T18:53:00Z"}]
    )


def test_miss_calls_provider_and_does_not_store_until_marked_passed() -> None:
    llm, provider, cache = _llm()
    r = _gen(llm)
    assert not r.cached and r.cache_key and len(provider.calls) == 1
    assert len(cache) == 0  # not passed yet
    _gen(llm)
    assert len(provider.calls) == 2  # still a miss: nothing was marked passed


def test_hit_after_mark_passed() -> None:
    llm, provider, cache = _llm()
    first = _gen(llm)
    llm.mark_passed(first)
    assert len(cache) == 1
    hit = _gen(llm)
    assert hit.cached and hit.api == "cache"
    assert hit.parsed == first.parsed
    assert len(provider.calls) == 1
    llm.mark_passed(hit)  # a hit is not re-stored
    assert len(cache) == 1


def test_hit_only_for_same_version_and_input() -> None:
    llm, provider, _ = _llm()
    llm.mark_passed(_gen(llm))
    provider._responses[("Out", "briefing.v2")] = Out(text="v2")
    assert not _gen(llm, version="briefing.v2").cached
    assert not _gen(llm, facts=[{"id": "F-2"}]).cached
    assert not _gen(llm, colors={"S1": "red"}).cached  # every field is in the key
    assert _gen(llm).cached


@pytest.mark.parametrize("bad", [FACTS, {"facts": FACTS}, "facts", None])
def test_cache_input_must_be_a_pydantic_model(bad: Any) -> None:
    llm, provider, _ = _llm()
    with pytest.raises(TypeError):
        llm.generate(prompt="p", schema=Out, model=MODEL, prompt_version="v1", cache_input=bad)
    assert provider.calls == []


def test_entry_for_other_schema_or_corrupt_entry_is_a_miss() -> None:
    llm, provider, cache = _llm()
    key = cache_key(prompt_version="briefing.v1", model=MODEL, cache_input=Inp(facts=FACTS))
    cache.put(key, CacheEntry("Other", MODEL, "briefing.v1", '{"text":"x"}'))
    assert not _gen(llm).cached
    cache.put(key, CacheEntry("Out", MODEL, "briefing.v1", '{"text":'))
    assert not _gen(llm).cached
    assert len(provider.calls) == 2
