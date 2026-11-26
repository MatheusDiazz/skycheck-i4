"""MockProvider: deterministic, schema-valid, and able to produce bad outputs on purpose."""

from __future__ import annotations

import json
from typing import Literal

import pytest
from pydantic import BaseModel, Field

from skycheck.contracts import BriefingSentence, PirepExtraction
from skycheck.llm.gemini import (
    BAD_MODES,
    LLMOutputInvalid,
    MockNotConfigured,
    MockProvider,
    MockRequest,
)

MODEL = "gemini-3.5-flash-lite"


class Sentence(BaseModel):
    text: str
    fact_ids: list[str]


class Sentences(BaseModel):
    """Like the M4 briefing output, but without minItems so bad modes stay parseable."""

    sentences: list[Sentence]


class Tiny(BaseModel):
    label: str
    count: int = 3
    kind: Literal["a", "b"]
    ratio: float | None


GOOD = Sentences(
    sentences=[
        Sentence(text="KLAL visibility 2 mi at 18:53Z.", fact_ids=["F-METAR-KLAL"]),
        Sentence(text="Ceiling 900 ft at KTPA.", fact_ids=["F-METAR-KTPA"]),
    ]
)


def _mock(**kw: object) -> MockProvider:
    return MockProvider({("Sentences", "briefing.v1"): GOOD}, **kw)  # type: ignore[arg-type]


def _call(p: MockProvider, prompt: str = "facts...") -> Sentences:
    return p.generate_structured(
        prompt=prompt, schema=Sentences, model=MODEL, prompt_version="briefing.v1"
    ).parsed


def test_canned_response_is_returned_and_deterministic() -> None:
    p = _mock()
    first = p.generate_structured(
        prompt="x", schema=Sentences, model=MODEL, prompt_version="briefing.v1"
    )
    second = p.generate_structured(
        prompt="x", schema=Sentences, model=MODEL, prompt_version="briefing.v1"
    )
    assert first.parsed == GOOD
    assert first.parsed == second.parsed
    assert first.raw_text == second.raw_text
    assert first.api == "mock" and first.model == MODEL and not first.cached
    assert len(p.calls) == 2 and p.calls[0].prompt == "x"


def test_registry_is_keyed_by_schema_and_prompt_version() -> None:
    other = Sentences(sentences=[Sentence(text="v2", fact_ids=["F-1"])])
    p = MockProvider({("Sentences", "briefing.v1"): GOOD, ("Sentences", "briefing.v2"): other})
    v2 = p.generate_structured(
        prompt="x", schema=Sentences, model=MODEL, prompt_version="briefing.v2"
    )
    assert v2.parsed == other
    assert _call(p) == GOOD


def test_callable_canned_and_responder_get_the_request() -> None:
    def echo(req: MockRequest) -> dict[str, object]:
        return {"sentences": [{"text": f"len {len(req.prompt)}", "fact_ids": ["F-1"]}]}

    by_key = MockProvider({("Sentences", "briefing.v1"): echo})
    assert _call(by_key, "abcd").sentences[0].text == "len 4"
    fallback = MockProvider(responder=echo)
    assert _call(fallback, "ab").sentences[0].text == "len 2"


def test_dict_and_json_string_canned_values() -> None:
    raw = GOOD.model_dump(mode="json")
    assert _call(MockProvider({("Sentences", "briefing.v1"): raw})) == GOOD
    assert _call(MockProvider({("Sentences", "briefing.v1"): json.dumps(raw)})) == GOOD


@pytest.mark.parametrize("schema", [Tiny, PirepExtraction, Sentences])
def test_default_mock_refuses_to_invent_an_answer(schema: type[BaseModel]) -> None:
    """Outside tests, a made-up PIREP would be a fake hazard: no canned answer -> error."""
    p = MockProvider()
    assert p.synthesize is False
    with pytest.raises(MockNotConfigured):
        p.generate_structured(prompt="x", schema=schema, model=MODEL, prompt_version="v")


def test_synthesizes_a_valid_instance_only_when_opted_in() -> None:
    p = MockProvider(synthesize=True)
    r = p.generate_structured(prompt="x", schema=Tiny, model=MODEL, prompt_version="v")
    assert r.parsed == Tiny(label="mock", count=3, kind="a", ratio=None)
    pirep = p.generate_structured(
        prompt="x", schema=PirepExtraction, model=MODEL, prompt_version="pirep.v1"
    )
    assert pirep.parsed.injection_suspected is False
    assert pirep.parsed.hazard == "turbulence"


def test_canned_answer_wins_over_synthesis() -> None:
    p = MockProvider({("Sentences", "briefing.v1"): GOOD}, synthesize=True)
    assert _call(p) == GOOD


def test_unsynthesizable_schema_asks_for_a_canned_response() -> None:
    with pytest.raises(MockNotConfigured):
        MockProvider(synthesize=True).generate_structured(
            prompt="x", schema=BriefingSentence, model=MODEL, prompt_version="v"
        )


def test_invalid_canned_output_raises_like_the_real_parser() -> None:
    p = MockProvider({("Tiny", "v"): {"label": "x", "kind": "zzz", "ratio": None}})
    with pytest.raises(LLMOutputInvalid) as ei:
        p.generate_structured(prompt="x", schema=Tiny, model=MODEL, prompt_version="v")
    assert ei.value.schema_name == "Tiny"
    assert "zzz" not in str(ei.value)  # raw output is kept on the exception, not in the message


# ------------------------------------------------------------------ bad modes


def test_bad_mode_wrong_numbers_changes_numbers_but_not_ids() -> None:
    out = _call(_mock(bad_mode="wrong_numbers"))
    assert out.sentences[0].text == "KLAL visibility 9 mi at 25:60Z."
    assert out.sentences[1].text == "Ceiling 907 ft at KTPA."
    assert [s.fact_ids for s in out.sentences] == [s.fact_ids for s in GOOD.sentences]


def test_bad_mode_wrong_numbers_also_changes_numeric_fields_when_schema_allows() -> None:
    good = PirepExtraction(
        location_ident="LAL",
        lat=None,
        lon=None,
        altitude_ft=3000,
        hazard="turbulence",
        severity="moderate",
        injection_suspected=False,
        confidence=0.5,
    )
    p = MockProvider({("PirepExtraction", "pirep.v1"): good}, bad_mode="wrong_numbers")
    out = p.generate_structured(
        prompt="x", schema=PirepExtraction, model=MODEL, prompt_version="pirep.v1"
    ).parsed
    # confidence 7.5 would break the schema (le=1), so the mock falls back to text-only
    # corruption; with no digits in the text fields the output stays identical.
    assert out.altitude_ft == 3000

    loose = MockProvider({("Tiny", "v"): {"label": "a1", "count": 3, "kind": "a", "ratio": 0.5}})
    loose.bad_mode = "wrong_numbers"
    t = loose.generate_structured(prompt="x", schema=Tiny, model=MODEL, prompt_version="v").parsed
    assert (t.label, t.count, t.ratio) == ("a8", 10, 7.5)


def test_bad_mode_missing_fact_ids_empties_every_list() -> None:
    out = _call(_mock(bad_mode="missing_fact_ids"))
    assert all(s.fact_ids == [] for s in out.sentences)


def test_bad_mode_unknown_fact_ids_cites_ids_not_in_input() -> None:
    out = _call(_mock(bad_mode="unknown_fact_ids"))
    cited = {f for s in out.sentences for f in s.fact_ids}
    assert cited and all(f.startswith("F-UNKNOWN-") for f in cited)


def test_bad_mode_go_wording() -> None:
    out = _call(_mock(bad_mode="go_wording"))
    assert all("clear to go" in s.text for s in out.sentences)


def test_bad_mode_invalid_json_raises_output_invalid() -> None:
    with pytest.raises(LLMOutputInvalid):
        _call(_mock(bad_mode="invalid_json"))


def test_bad_modes_are_deterministic() -> None:
    for mode in BAD_MODES:
        if mode == "invalid_json":
            continue
        assert _call(_mock(bad_mode=mode)) == _call(_mock(bad_mode=mode))


def test_missing_fact_ids_against_real_contract_fails_the_parse() -> None:
    """BriefingSentence requires >=1 fact id, so this bad output can never reach the UI."""

    class Wrapper(BaseModel):
        sentences: list[BriefingSentence] = Field(min_length=1)

    canned = {"sentences": [{"text": "x", "fact_ids": ["F-1"]}]}
    p = MockProvider({("Wrapper", "v"): canned}, bad_mode="missing_fact_ids")
    with pytest.raises(LLMOutputInvalid):
        p.generate_structured(prompt="x", schema=Wrapper, model=MODEL, prompt_version="v")


def test_unknown_bad_mode_rejected() -> None:
    with pytest.raises(ValueError):
        MockProvider(bad_mode="nope")  # type: ignore[arg-type]
