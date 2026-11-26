"""GeminiProvider against a fake client: request shape, no sampling params, retry, fallback."""

from __future__ import annotations

import importlib
import json
import logging
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, Field, SecretStr

from skycheck.config import Settings
from skycheck.contracts import Briefing, PirepExtraction
from skycheck.llm import gemini
from skycheck.llm.gemini import (
    FORBIDDEN_SAMPLING_PARAMS,
    MAX_SENDS_PER_CALL,
    GeminiProvider,
    LLMConfigError,
    LLMError,
    LLMOutputInvalid,
    LLMUnavailable,
    MockProvider,
    build_generate_content_request,
    build_interactions_request,
    gemini_schema,
    get_provider,
)

MODEL = "gemini-3.5-flash-lite"
SECRET_PROMPT = "PIREP UA /OV LAL /TM 1850 /FL030 /TP C172 /TB MOD -- unique-prompt-marker"


class Pair(BaseModel):
    city: str = Field(min_length=1, max_length=40)
    tags: list[str] = Field(min_length=1, max_length=3)
    pattern: str = Field(pattern=r"^[A-Z]+$")  # a property *named* like a keyword


GOOD = '{"city": "Tampa", "tags": ["a"], "pattern": "ABC"}'


class StatusError(Exception):
    def __init__(self, status: int, msg: str = "") -> None:
        super().__init__(msg or f"status {status}")
        self.status_code = status


Behavior = Callable[[dict[str, Any]], Any]


class FakeClient:
    """Records every call. Each list holds behaviors consumed one per call."""

    def __init__(
        self,
        interactions: list[Behavior] | None = None,
        generate: list[Behavior] | None = None,
        *,
        has_interactions: bool = True,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._i = list(interactions or [])
        self._g = list(generate or [])
        if has_interactions:
            self.interactions = SimpleNamespace(create=self._create)
        self.models = SimpleNamespace(generate_content=self._generate)

    def _create(self, **kw: Any) -> Any:
        self.calls.append(("interactions", kw))
        return self._i.pop(0)(kw)

    def _generate(self, **kw: Any) -> Any:
        self.calls.append(("generate_content", kw))
        return self._g.pop(0)(kw)


def interaction_ok(text: str = GOOD) -> Behavior:
    usage = SimpleNamespace(
        total_input_tokens=11, total_output_tokens=7, total_thought_tokens=2, total_tokens=20
    )
    return lambda kw: SimpleNamespace(status="completed", output_text=text, usage=usage)


def generate_ok(text: str = GOOD) -> Behavior:
    usage = SimpleNamespace(
        prompt_token_count=10,
        candidates_token_count=5,
        thoughts_token_count=1,
        total_token_count=16,
    )
    return lambda kw: SimpleNamespace(text=text, usage_metadata=usage)


def raises(exc: BaseException) -> Behavior:
    def f(kw: dict[str, Any]) -> Any:
        raise exc

    return f


def provider(client: FakeClient) -> tuple[GeminiProvider, list[float]]:
    sleeps: list[float] = []
    return GeminiProvider(client=client, timeout_s=12.0, sleep=sleeps.append), sleeps


def call(p: GeminiProvider, schema: type[BaseModel] = Pair) -> Any:
    return p.generate_structured(
        prompt=SECRET_PROMPT, schema=schema, model=MODEL, prompt_version="test.v1"
    )


def _all_keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        return set(node) | {k for v in node.values() for k in _all_keys(v)}
    if isinstance(node, list):
        return {k for v in node for k in _all_keys(v)}
    return set()


# ------------------------------------------------------------------ request shape


def test_interactions_request_has_structured_output_and_no_sampling_params() -> None:
    client = FakeClient([interaction_ok()])
    p, _ = provider(client)
    r = call(p)
    assert r.parsed.city == "Tampa" and r.api == "interactions"
    assert (r.input_tokens, r.output_tokens, r.thought_tokens, r.total_tokens) == (11, 7, 2, 20)

    ((api, kw),) = client.calls
    assert api == "interactions"
    assert kw["model"] == MODEL and kw["input"] == SECRET_PROMPT
    assert kw["response_format"]["type"] == "text"
    assert kw["response_format"]["mime_type"] == "application/json"
    assert kw["response_format"]["schema"] == gemini_schema(Pair)
    assert kw["generation_config"] == {"thinking_level": "low"}
    assert kw["timeout"] == 12.0
    assert kw["store"] is False
    assert not (_all_keys(kw) & FORBIDDEN_SAMPLING_PARAMS)
    assert not ({"temperature", "top_p", "top_k"} & _all_keys(kw))


def test_generate_content_request_has_structured_output_and_no_sampling_params() -> None:
    client = FakeClient(generate=[generate_ok()], has_interactions=False)
    p, _ = provider(client)
    r = call(p)
    assert r.api == "generate_content" and r.total_tokens == 16

    ((api, kw),) = client.calls
    assert api == "generate_content"
    cfg = kw["config"]
    assert cfg["response_mime_type"] == "application/json"
    assert cfg["response_json_schema"] == gemini_schema(Pair)
    assert cfg["thinking_config"] == {"thinking_level": "low"}
    assert not ({"temperature", "top_p", "top_k", "seed"} & _all_keys(kw))


@pytest.mark.parametrize("schema", [Pair, Briefing, PirepExtraction])
def test_builders_never_emit_sampling_params(schema: type[BaseModel]) -> None:
    for build in (build_interactions_request, build_generate_content_request):
        for tl in ("low", None):
            req = build(prompt="x", schema=schema, model=MODEL, thinking_level=tl)
            assert not ({"temperature", "top_p", "top_k", "seed"} & _all_keys(req))


def test_schema_strips_ignored_keywords_but_keeps_property_names_and_min_items() -> None:
    s = gemini_schema(Pair)
    keys = _all_keys(s)
    assert not ({"minLength", "maxLength", "uniqueItems"} & keys)
    assert "pattern" in s["properties"]  # the property survives
    assert "pattern" not in s["properties"]["pattern"]  # the keyword does not
    assert s["properties"]["tags"]["minItems"] == 1 and s["properties"]["tags"]["maxItems"] == 3


def test_parse_still_enforces_stripped_constraints() -> None:
    """Gemini ignores maxLength; our model_validate_json does not."""
    long_city = json.dumps({"city": "x" * 41, "tags": ["a"], "pattern": "ABC"})
    p, _ = provider(FakeClient([interaction_ok(long_city)]))
    with pytest.raises(LLMOutputInvalid):
        call(p)


# ------------------------------------------------------------------ retry


def test_one_retry_on_transient_then_success() -> None:
    client = FakeClient([raises(StatusError(503)), interaction_ok()])
    p, sleeps = provider(client)
    assert call(p).parsed.city == "Tampa"
    assert len(client.calls) == 2 and sleeps == [1.0]


def test_timeout_retried_exactly_once_then_unavailable() -> None:
    client = FakeClient([raises(TimeoutError()), raises(TimeoutError())])
    p, sleeps = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    assert len(client.calls) == 2 and len(sleeps) == 1  # no generate_content after a timeout


@pytest.mark.parametrize("status", [400, 401, 403])
def test_non_transient_error_is_not_retried(status: int) -> None:
    client = FakeClient([raises(StatusError(status, "bad request: schema too deep"))])
    p, sleeps = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    assert len(client.calls) == 1 and sleeps == []


def test_parse_failure_is_not_retried_or_repaired() -> None:
    client = FakeClient([interaction_ok('```json\n{"city": "Tampa"}\n```')])
    p, _ = provider(client)
    with pytest.raises(LLMOutputInvalid) as ei:
        call(p)
    assert len(client.calls) == 1
    assert ei.value.raw_text and ei.value.raw_text.startswith("```")


def test_empty_output_is_invalid() -> None:
    p, _ = provider(FakeClient([interaction_ok("")]))
    with pytest.raises(LLMOutputInvalid):
        call(p)


# ------------------------------------------------------------------ fallback


def test_falls_back_when_sdk_has_no_interactions() -> None:
    client = FakeClient(generate=[generate_ok(), generate_ok()], has_interactions=False)
    p, _ = provider(client)
    assert call(p).api == "generate_content"
    assert call(p).api == "generate_content"
    assert [a for a, _ in client.calls] == ["generate_content", "generate_content"]


@pytest.mark.parametrize(
    "exc",
    [
        StatusError(404, "not found"),
        StatusError(501, "not implemented"),
        StatusError(400, "Interactions are not supported for this model"),
        NotImplementedError(),
    ],
)
def test_falls_back_on_not_supported(exc: BaseException) -> None:
    client = FakeClient([raises(exc)], generate=[generate_ok()])
    p, _ = provider(client)
    r = call(p)
    assert r.api == "generate_content"
    assert [a for a, _ in client.calls] == ["interactions", "generate_content"]


def test_thinking_level_rejection_resends_without_it() -> None:
    client = FakeClient(
        [raises(StatusError(400, "thinking_level is not supported")), interaction_ok()]
    )
    p, _ = provider(client)
    assert call(p).api == "interactions"
    assert "generation_config" in client.calls[0][1]
    assert "generation_config" not in client.calls[1][1]


# ------------------------------------------------------------------ attempt budget

THINKING_400 = "thinking_level is not supported"


def test_worst_case_failure_sequence_sends_at_most_twice() -> None:
    """Reviewer probe: 503, 400-thinking, 503, 404, 503, 400 used to make 6 sends."""
    seq: list[BaseException] = [
        StatusError(503),
        StatusError(400, THINKING_400),
        StatusError(503),
        StatusError(404, "not found"),
        StatusError(503),
        StatusError(400, "bad request"),
    ]
    client = FakeClient([raises(e) for e in seq], generate=[raises(e) for e in seq])
    p, sleeps = provider(client)
    with pytest.raises(LLMError) as ei:
        call(p)
    assert len(client.calls) <= 2
    assert len(client.calls) == MAX_SENDS_PER_CALL == 2
    assert isinstance(ei.value, LLMUnavailable)
    assert ei.value.status_code == 400 and ei.value.error_type == "StatusError"
    assert len(sleeps) == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (StatusError(503), StatusError(503)),
        (StatusError(503), StatusError(400, THINKING_400)),
        (StatusError(503), StatusError(404, "not found")),
        (StatusError(400, THINKING_400), StatusError(503)),
        (StatusError(400, THINKING_400), StatusError(404, "not found")),
        (StatusError(400, THINKING_400), StatusError(400, THINKING_400)),
        (StatusError(404, "not found"), StatusError(503)),
        (StatusError(404, "not found"), StatusError(400, THINKING_400)),
        (NotImplementedError(), TimeoutError()),
    ],
)
def test_every_pair_of_recoverable_failures_stops_after_two_sends(
    first: BaseException, second: BaseException
) -> None:
    more = [raises(StatusError(503))] * 4
    client = FakeClient([raises(first), raises(second), *more], generate=[raises(second), *more])
    p, _ = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    assert len(client.calls) == 2


def test_budget_exhaustion_still_records_thinking_rejection_for_next_call() -> None:
    client = FakeClient(
        [raises(StatusError(503)), raises(StatusError(400, THINKING_400)), interaction_ok()]
    )
    p, _ = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    assert call(p).api == "interactions"
    assert "generation_config" not in client.calls[2][1]


def test_sdk_exception_is_not_chained_and_its_text_is_not_kept() -> None:
    leaky = StatusError(400, "bad request near: PIREP UA /OV LAL unique-prompt-marker")
    p, _ = provider(FakeClient([raises(leaky)]))
    with pytest.raises(LLMUnavailable) as ei:
        call(p)
    e = ei.value
    assert e.__cause__ is None and e.__suppress_context__ is True
    assert e.error_type == "StatusError" and e.status_code == 400
    assert "unique-prompt-marker" not in str(e) and "PIREP" not in str(e)


# ------------------------------------------------------------------ private SDK module


class APIConnectionError(Exception):
    """Same name as the SDK's private class: matched by duck typing."""


@pytest.fixture
def no_private_interactions_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate an SDK upgrade that removed the private module (SDK only via gemini.py)."""
    private = "google.genai._interactions"
    monkeypatch.setitem(sys.modules, private, None)  # type: ignore[arg-type]
    parent = sys.modules.get("google.genai")
    if parent is not None:
        monkeypatch.delattr(parent, "_interactions", raising=False)
    with pytest.raises(ImportError):
        importlib.import_module(private)
    assert gemini._interactions_transport_errors() == ()


@pytest.mark.usefixtures("no_private_interactions_module")
@pytest.mark.parametrize(
    "exc",
    [StatusError(503), APIConnectionError("reset"), TimeoutError(), StatusError(400, "bad")],
)
def test_missing_private_sdk_module_still_raises_llm_error(exc: BaseException) -> None:
    client = FakeClient([raises(exc), raises(exc)])
    p, _ = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    transient = not (isinstance(exc, StatusError) and exc.status_code == 400)
    assert len(client.calls) == (2 if transient else 1)


@pytest.mark.usefixtures("no_private_interactions_module")
def test_missing_private_sdk_module_transient_then_success() -> None:
    client = FakeClient([raises(APIConnectionError("reset")), interaction_ok()])
    p, _ = provider(client)
    assert call(p).parsed.city == "Tampa"


def test_broken_classifier_still_raises_llm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(exc: BaseException) -> bool:
        raise ImportError("google.genai._interactions moved")

    monkeypatch.setattr(gemini, "_is_transient", boom)
    client = FakeClient([raises(StatusError(503))])
    p, _ = provider(client)
    with pytest.raises(LLMUnavailable):
        call(p)
    assert len(client.calls) == 1


# ------------------------------------------------------------------ interaction status


@pytest.mark.parametrize("status", ["failed", "incomplete", "budget_exceeded", "in_progress", None])
def test_non_completed_interaction_status_is_invalid_output(status: str | None) -> None:
    usage = SimpleNamespace(
        total_input_tokens=1, total_output_tokens=1, total_thought_tokens=0, total_tokens=2
    )
    client = FakeClient([lambda kw: SimpleNamespace(status=status, output_text=GOOD, usage=usage)])
    p, _ = provider(client)
    with pytest.raises(LLMOutputInvalid) as ei:
        call(p)
    assert ei.value.schema_name == "Pair"
    assert len(client.calls) == 1  # not retried, not parsed


# ------------------------------------------------------------------ logging


def test_logs_model_latency_tokens_but_never_the_prompt(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="skycheck.llm")
    client = FakeClient([raises(StatusError(503)), interaction_ok()])
    p, _ = provider(client)
    call(p)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert MODEL in text and "latency_ms=" in text and "total_tokens=20" in text
    assert "unique-prompt-marker" not in text and "PIREP" not in text


# ------------------------------------------------------------------ factory


def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_get_provider_defaults_to_mock() -> None:
    assert isinstance(get_provider(_settings()), MockProvider)


def test_get_provider_gemini_requires_key() -> None:
    with pytest.raises(LLMConfigError):
        get_provider(_settings(llm_provider="gemini", gemini_api_key=None))
    with pytest.raises(LLMConfigError):
        get_provider(_settings(llm_provider="gemini", gemini_api_key=SecretStr("")))


def test_get_provider_gemini_with_key_builds_real_client_without_leaking_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key = "test-key-not-real-0123456789"
    p = get_provider(_settings(llm_provider="gemini", gemini_api_key=SecretStr(key)))
    assert isinstance(p, GeminiProvider)
    assert key not in repr(p) and key not in caplog.text


def test_gemini_provider_without_key_or_client_fails_fast() -> None:
    with pytest.raises(LLMConfigError):
        GeminiProvider()


# ---- second safety review: continuation off, errors stay LLMError ----------------------
def test_forbidden_param_guard_raises_llm_error() -> None:
    from skycheck.llm.gemini import LLMConfigError, _no_forbidden_params

    with pytest.raises(LLMConfigError):
        _no_forbidden_params({"generation_config": {"temperature": 0}})
