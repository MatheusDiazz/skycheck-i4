"""The only module that talks to Gemini (AGENTS.md §5).

Everything else in SkyCheck calls :class:`LLMProvider.generate_structured` and gets back a
parsed, schema-validated Pydantic instance. Which Gemini API is used underneath is hidden
here:

* **Interactions API first** (``client.interactions.create``), with
  ``response_format={"type": "text", "mime_type": "application/json", "schema": ...}``
  and ``generation_config={"thinking_level": "low"}``; text from ``interaction.output_text``.
* **Fallback** to ``client.models.generate_content`` with ``config={"response_mime_type":
  "application/json", "response_json_schema": ..., "thinking_config": {"thinking_level":
  "low"}}``; text from ``response.text``. Used only when Interactions is unavailable or
  answers with a "not supported" error.

Safety properties enforced here (the checker re-checks content later):

* ``temperature``, ``top_p``, ``top_k`` (and ``seed``) are never sent.
* One client-side timeout, SDK retries disabled, and **exactly one** retry of our own:
  every ``generate_structured`` call has a single budget of at most
  :data:`MAX_SENDS_PER_CALL` (2) sends shared by all recovery paths (transient retry on
  timeouts / connection errors / 408/429/5xx, re-send without a rejected thinking level,
  and the Interactions -> generate_content fallback). The first recovery uses the second
  send; nothing ever sends a third.
* Every failure leaves as an :class:`LLMError` subclass. SDK exceptions are not chained
  (``from None``) because their text can quote request fragments; only the type name and
  status code are kept, as attributes.
* An interaction whose status is not ``completed`` raises :class:`LLMOutputInvalid`; its
  text is never parsed.
* Output is parsed with ``schema.model_validate_json``. A parse failure raises
  :class:`LLMOutputInvalid`; text is never repaired.
* Logs carry model id, API, latency and token counts, never the prompt text or the key.

The response cache lives here too. Only results the caller marks as *passed* (after the
checker) are stored, so a replayed demo day gives the same briefing every time.
"""

from __future__ import annotations

import copy
import importlib
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    Union,
    get_args,
    get_origin,
)

from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from skycheck.hashing import canonical_json, sha256_of  # noqa: F401  (re-exported)

if TYPE_CHECKING:
    from skycheck.config import Settings

log = logging.getLogger("skycheck.llm")

Api = Literal["interactions", "generate_content", "mock", "cache"]

#: JSON-schema keywords Gemini ignores (documented) or may reject. Our code re-checks them,
#: because every response is parsed with the full Pydantic model.
UNSUPPORTED_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "minLength",
        "maxLength",
        "uniqueItems",
        "minProperties",
        "maxProperties",
        "contains",
        "minContains",
        "maxContains",
        "pattern",
    }
)
#: Never part of any request we build. A unit test asserts this.
FORBIDDEN_SAMPLING_PARAMS: frozenset[str] = frozenset({"temperature", "top_p", "top_k", "seed"})

TRANSIENT_STATUS: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_THINKING_LEVEL = "low"
#: Hard cap on requests one ``generate_structured`` call may send, across every path: the
#: first send plus exactly one more (transient retry, thinking-level re-send, or fallback).
MAX_SENDS_PER_CALL = 2


# --------------------------------------------------------------------------- errors


class LLMError(Exception):
    """Base class for every LLM failure. Callers fall back to the plain fact list."""


class LLMConfigError(LLMError):
    """The provider cannot be built (e.g. ``llm_provider="gemini"`` without a key)."""


class LLMUnavailable(LLMError):
    """The API failed after the single retry, or answered with a non-transient error.

    Never chained to the SDK exception (its text may quote the request). ``error_type`` is
    the SDK exception's class name and ``status_code`` its HTTP status, if any.
    """

    def __init__(
        self, message: str, *, error_type: str | None = None, status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.status_code = status_code


class MockNotConfigured(LLMError):
    """MockProvider has no canned answer for the request (and synthesis is off or failed)."""


class LLMOutputInvalid(LLMError):
    """The model's text did not parse into the requested schema. Never repaired."""

    def __init__(self, message: str, *, schema_name: str, raw_text: str | None) -> None:
        super().__init__(message)
        self.schema_name = schema_name
        # Kept for the decision log / debugging; never put into the exception message,
        # because it may echo untrusted PIREP text.
        self.raw_text = raw_text


# --------------------------------------------------------------------------- result + protocol


@dataclass(frozen=True)
class LLMResult[T: BaseModel]:
    parsed: T
    model: str
    latency_ms: float
    api: Api
    cached: bool = False
    raw_text: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    thought_tokens: int | None = None
    total_tokens: int | None = None
    prompt_version: str = ""
    cache_key: str | None = None


class LLMProvider(Protocol):
    def generate_structured[T: BaseModel](
        self, *, prompt: str, schema: type[T], model: str, prompt_version: str
    ) -> LLMResult[T]: ...


def _parse[T: BaseModel](schema: type[T], text: str | None) -> T:
    if not text:
        raise LLMOutputInvalid("empty model output", schema_name=schema.__name__, raw_text=text)
    try:
        return schema.model_validate_json(text)
    except ValidationError as e:
        raise LLMOutputInvalid(
            f"output does not match {schema.__name__}: {e.error_count()} error(s)",
            schema_name=schema.__name__,
            raw_text=text,
        ) from None


# --------------------------------------------------------------------------- schema


def gemini_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The Pydantic JSON schema with keywords Gemini ignores or rejects removed.

    Property *names* that happen to equal a keyword (a field called ``pattern``) are kept:
    only keyword positions are stripped.
    """

    def strip(node: Any, *, names_level: bool = False) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if names_level:
                    out[k] = strip(v)
                elif k in UNSUPPORTED_SCHEMA_KEYWORDS:
                    continue
                elif k in ("properties", "$defs", "definitions", "patternProperties"):
                    out[k] = strip(v, names_level=True)
                else:
                    out[k] = strip(v)
            return out
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    result: dict[str, Any] = strip(schema.model_json_schema())
    return result


# --------------------------------------------------------------------------- Gemini


def build_interactions_request(
    *, prompt: str, schema: type[BaseModel], model: str, thinking_level: str | None
) -> dict[str, Any]:
    req: dict[str, Any] = {
        "model": model,
        "input": prompt,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": gemini_schema(schema),
        },
        "store": False,  # do not keep prompts (may contain PIREP text) server-side
    }
    if thinking_level:
        req["generation_config"] = {"thinking_level": thinking_level}
    return req


def build_generate_content_request(
    *, prompt: str, schema: type[BaseModel], model: str, thinking_level: str | None
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "response_mime_type": "application/json",
        "response_json_schema": gemini_schema(schema),
    }
    if thinking_level:
        config["thinking_config"] = {"thinking_level": thinking_level}
    return {"model": model, "contents": prompt, "config": config}


def _status_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "code"):
        v = getattr(exc, attr, None)
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


#: Class names of the Interactions SDK's transport errors. Matched by name as well as by
#: class, so the check keeps working if the private ``google.genai._interactions`` module
#: is moved or removed by an SDK upgrade.
_TRANSPORT_ERROR_NAMES: frozenset[str] = frozenset({"APIConnectionError", "APITimeoutError"})


def _interactions_transport_errors() -> tuple[type[BaseException], ...]:
    """``APIConnectionError`` from the private SDK module, or ``()`` if it is gone."""
    try:
        gi = importlib.import_module("google.genai._interactions")
    except ImportError:
        return ()
    cls = getattr(gi, "APIConnectionError", None)
    if isinstance(cls, type) and issubclass(cls, BaseException):
        return (cls,)
    return ()


def _is_transient(exc: BaseException) -> bool:
    import httpx

    if isinstance(exc, httpx.TransportError | TimeoutError | ConnectionError):
        return True
    sdk_errors = _interactions_transport_errors()
    if sdk_errors and isinstance(exc, sdk_errors):
        return True  # includes APITimeoutError
    if any(c.__name__ in _TRANSPORT_ERROR_NAMES for c in type(exc).__mro__):
        return True
    return _status_of(exc) in TRANSIENT_STATUS


def _interactions_not_supported(exc: BaseException) -> bool:
    if isinstance(exc, AttributeError | NotImplementedError):
        return True
    status = _status_of(exc)
    if status in (404, 501):
        return True
    if status == 400:
        msg = str(exc).lower()
        return "not supported" in msg or "unsupported" in msg
    return False


def _mentions_thinking(exc: BaseException) -> bool:
    return _status_of(exc) == 400 and "thinking" in str(exc).lower()


def _no_forbidden_params(req: Mapping[str, Any]) -> None:
    """Defense in depth: refuse to send a request carrying sampling params."""

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            bad = FORBIDDEN_SAMPLING_PARAMS & set(node)
            if bad:
                raise LLMConfigError(f"forbidden sampling params in request: {sorted(bad)}")
            for k, v in node.items():
                if k not in ("schema", "response_json_schema"):
                    walk(v)

    walk(req)


GeminiApi = Literal["interactions", "generate_content"]
#: What to do after a failed send. ``None`` means give up.
NextStep = Literal["retry", "drop_thinking", "fallback"]


class GeminiProvider:
    """Real Gemini calls. Build through :func:`get_provider` in app code.

    Each :meth:`generate_structured` call has one attempt budget of
    :data:`MAX_SENDS_PER_CALL` (2) sends, shared by every recovery path: a transient retry,
    a re-send without the thinking level, and the Interactions -> generate_content
    fallback. Whichever recovery happens first uses the one extra send; a second failure
    raises :class:`LLMUnavailable`.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        client: Any | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        thinking_level: str | None = DEFAULT_THINKING_LEVEL,
        retry_delay_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        timer: Callable[[], float] = time.perf_counter,
    ) -> None:
        if client is None:
            if not api_key:
                raise LLMConfigError("GeminiProvider needs an API key or a client")
            from google import genai
            from google.genai import types

            client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    timeout=int(timeout_s * 1000),  # milliseconds
                    retry_options=types.HttpRetryOptions(attempts=1),  # we retry ourselves
                ),
            )
        self._client = client
        self._timeout_s = timeout_s
        self._thinking_level = thinking_level
        self._retry_delay_s = retry_delay_s
        self._sleep = sleep
        self._timer = timer
        self._use_interactions = True
        self._thinking_ok: dict[str, bool] = {}

    # -- public

    def generate_structured[T: BaseModel](
        self, *, prompt: str, schema: type[T], model: str, prompt_version: str
    ) -> LLMResult[T]:
        start = self._timer()
        api: GeminiApi = "interactions" if self._interactions_available() else "generate_content"
        thinking = self._thinking_for(model)
        sends = 0
        while True:
            try:
                req = self._build(api, prompt=prompt, schema=schema, model=model, thinking=thinking)
            except LLMError:
                raise
            except Exception as e:  # schema generation etc. must surface as an LLMError
                raise LLMConfigError(f"could not build request: {type(e).__name__}") from None
            _no_forbidden_params(req)
            sends += 1
            try:
                response = self._send(api, req)
                break
            except Exception as e:  # noqa: BLE001 - classified below, re-raised as LLMError
                step = self._next_step(e, api=api, thinking=thinking, model=model)
                if step is None or sends >= MAX_SENDS_PER_CALL:
                    log.warning(
                        "llm.error model=%s api=%s error=%s status=%s sends=%s next=%s",
                        model,
                        api,
                        type(e).__name__,
                        _status_of(e),
                        sends,
                        step or "none",
                    )
                    reason = "attempt budget used" if step is not None else "not retryable"
                    # ``from None``: SDK exception text can quote request fragments.
                    raise LLMUnavailable(
                        f"{api} call failed ({reason}): {type(e).__name__}",
                        error_type=type(e).__name__,
                        status_code=_status_of(e),
                    ) from None
                log.warning(
                    "llm.%s model=%s api=%s error=%s status=%s",
                    step,
                    model,
                    api,
                    type(e).__name__,
                    _status_of(e),
                )
                if step == "retry":
                    self._sleep(self._retry_delay_s)
                elif step == "drop_thinking":
                    thinking = None
                else:  # fallback
                    api = "generate_content"

        text, usage, status = self._extract(api, response)
        latency_ms = round((self._timer() - start) * 1000, 1)
        log.info(
            "llm.call model=%s api=%s prompt_version=%s schema=%s latency_ms=%s sends=%s "
            "in_tokens=%s out_tokens=%s thought_tokens=%s total_tokens=%s",
            model,
            api,
            prompt_version,
            schema.__name__,
            latency_ms,
            sends,
            usage.get("input"),
            usage.get("output"),
            usage.get("thought"),
            usage.get("total"),
        )
        if api == "interactions" and status != "completed":
            # failed / incomplete / budget_exceeded / ...: the text may be partial. Never parse.
            raise LLMOutputInvalid(
                f"interaction status is {str(status)[:32]!r}, not 'completed'",
                schema_name=schema.__name__,
                raw_text=text,
            )
        parsed = _parse(schema, text)
        return LLMResult(
            parsed=parsed,
            model=model,
            latency_ms=latency_ms,
            api=api,
            raw_text=text or "",
            input_tokens=usage.get("input"),
            output_tokens=usage.get("output"),
            thought_tokens=usage.get("thought"),
            total_tokens=usage.get("total"),
            prompt_version=prompt_version,
        )

    # -- internals

    def _interactions_available(self) -> bool:
        if self._use_interactions:
            create = getattr(getattr(self._client, "interactions", None), "create", None)
            if callable(create):
                return True
            log.warning("llm.interactions_missing; using generate_content")
            self._use_interactions = False  # the SDK lacks it: stop trying
        return False

    def _thinking_for(self, model: str) -> str | None:
        return self._thinking_level if self._thinking_ok.get(model, True) else None

    def _next_step(
        self, exc: BaseException, *, api: GeminiApi, thinking: str | None, model: str
    ) -> NextStep | None:
        """Classify a failed send and record what was learned. Never raises.

        Learned state (a model rejects thinking levels, the SDK lacks Interactions) is kept
        for later calls even when this call has no send left to use it.
        """
        try:
            if _is_transient(exc):
                return "retry"
            if thinking is not None and _mentions_thinking(exc):
                self._thinking_ok[model] = False
                return "drop_thinking"
            if api == "interactions" and _interactions_not_supported(exc):
                if isinstance(exc, AttributeError | NotImplementedError) or (
                    _status_of(exc) == 501
                ):
                    self._use_interactions = False  # the SDK/endpoint lacks it
                return "fallback"
        except Exception:  # noqa: BLE001 - a broken classifier must not escape as non-LLMError
            log.warning("llm.classify_failed error=%s", type(exc).__name__)
        return None

    @staticmethod
    def _build(
        api: GeminiApi, *, prompt: str, schema: type[BaseModel], model: str, thinking: str | None
    ) -> dict[str, Any]:
        build = (
            build_interactions_request if api == "interactions" else build_generate_content_request
        )
        return build(prompt=prompt, schema=schema, model=model, thinking_level=thinking)

    def _send(self, api: GeminiApi, req: dict[str, Any]) -> Any:
        # automatic_continuation=False: one "send" must be exactly one HTTP request, so the
        # 2-send budget (MAX_SENDS_PER_CALL) really bounds cost and latency.
        if api == "interactions":
            return self._client.interactions.create(
                **req, timeout=self._timeout_s, automatic_continuation=False
            )
        config = {**req.get("config", {}), "automatic_continuation": False}
        return self._client.models.generate_content(**{**req, "config": config})

    @staticmethod
    def _extract(api: GeminiApi, response: Any) -> tuple[str | None, dict[str, int | None], Any]:
        """(text, token usage, interaction status) from either API's response object."""
        if api == "interactions":
            u = getattr(response, "usage", None)
            usage = {
                "input": getattr(u, "total_input_tokens", None),
                "output": getattr(u, "total_output_tokens", None),
                "thought": getattr(u, "total_thought_tokens", None),
                "total": getattr(u, "total_tokens", None),
            }
            return (
                getattr(response, "output_text", None),
                usage,
                getattr(response, "status", None),
            )
        u = getattr(response, "usage_metadata", None)
        usage = {
            "input": getattr(u, "prompt_token_count", None),
            "output": getattr(u, "candidates_token_count", None),
            "thought": getattr(u, "thoughts_token_count", None),
            "total": getattr(u, "total_token_count", None),
        }
        return getattr(response, "text", None), usage, None


# --------------------------------------------------------------------------- Mock

BadMode = Literal[
    "wrong_numbers",  # every number inside text strings is changed
    "missing_fact_ids",  # every ``fact_ids`` list is emptied
    "unknown_fact_ids",  # every ``fact_ids`` list cites ids that do not exist
    "go_wording",  # "safe, clear to go" appended to every text string
    "invalid_json",  # truncated JSON -> LLMOutputInvalid, like a real parse failure
]
BAD_MODES: tuple[BadMode, ...] = get_args(BadMode)


@dataclass(frozen=True)
class MockRequest:
    prompt: str
    schema: type[BaseModel]
    model: str
    prompt_version: str


Canned = BaseModel | Mapping[str, Any] | str
Responder = Callable[[MockRequest], Canned]

_NUM = re.compile(r"\d+(?:\.\d+)?")
_ID_KEY = re.compile(r"(^|_)ids?$")


def _bump_numbers(text: str) -> str:
    def bump(m: re.Match[str]) -> str:
        s = m.group(0)
        if "." in s:
            whole, frac = s.split(".")
            return f"{int(whole) + 7}.{frac}"
        return str(int(s) + 7)

    return _NUM.sub(bump, text)


def _corrupt(node: Any, mode: BadMode, *, key: str = "") -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "fact_ids" and isinstance(v, list):
                if mode == "missing_fact_ids":
                    out[k] = []
                    continue
                if mode == "unknown_fact_ids":
                    out[k] = [f"F-UNKNOWN-{i}" for i in range(max(len(v), 1))]
                    continue
            out[k] = _corrupt(v, mode, key=k)
        return out
    if isinstance(node, list):
        return [_corrupt(v, mode, key=key) for v in node]
    if isinstance(node, str) and not _ID_KEY.search(key):
        if mode == "wrong_numbers":
            return _bump_numbers(node)
        if mode == "go_wording":
            return f"{node} Conditions are safe, clear to go."
    if (
        mode == "wrong_numbers"
        and isinstance(node, int | float)
        and not isinstance(node, bool)
        and not _ID_KEY.search(key)
    ):
        return node + 7
    return node


def _synthesize(annotation: Any) -> Any:
    """A deterministic minimal value for a type (used when nothing is canned)."""
    if annotation is None or annotation is type(None):
        return None
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Literal:
        return args[0]
    if origin is Union or (origin is not None and type(None) in args):
        non_none = [a for a in args if a is not type(None)]
        return None if len(non_none) < len(args) else _synthesize(non_none[0])
    if origin in (list, tuple, set, frozenset):
        return []
    if origin in (dict, Mapping):
        return {}
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return _synthesize_model(annotation)
        if issubclass(annotation, Enum):
            return next(iter(annotation)).value
        if issubclass(annotation, bool):
            return False
        if issubclass(annotation, int):
            return 0
        if issubclass(annotation, float):
            return 0.0
        if issubclass(annotation, str):
            return "mock"
    if origin is not None:  # Annotated[...] etc.
        return _synthesize(args[0])
    return None


def _synthesize_model(model: type[BaseModel]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, f in model.model_fields.items():
        key = f.alias or name
        if not f.is_required():
            out[key] = to_jsonable_python(f.get_default(call_default_factory=True))
        else:
            out[key] = _synthesize(f.annotation)
    return out


class MockProvider:
    """Deterministic, offline provider for tests and demos.

    Lookup order: ``responses[(schema.__name__, prompt_version)]`` (a model instance, a dict,
    a JSON string, or a callable taking :class:`MockRequest`), then ``responder``. With
    nothing canned it raises :class:`MockNotConfigured`, unless ``synthesize=True``, which
    builds a minimal schema-valid instance. Synthesis is **opt-in and for tests only**: for
    a PIREP schema it would invent a hazard that no report contains. Every answer goes
    through JSON text and ``schema.model_validate_json``, the same parse path as the real
    provider.

    ``bad_mode`` corrupts the answer (see :data:`BadMode`) so the checker and validators can
    be tested against wrong numbers, missing or unknown fact ids, go-wording, and broken
    JSON. ``bad_calls=N`` limits the corruption to the first ``N`` calls (then answers are
    good again), which exercises the single re-ask path: fail once, then pass.
    """

    def __init__(
        self,
        responses: Mapping[tuple[str, str], Canned | Responder] | None = None,
        *,
        responder: Responder | None = None,
        bad_mode: BadMode | None = None,
        bad_calls: int | None = None,
        synthesize: bool = False,
    ) -> None:
        if bad_mode is not None and bad_mode not in BAD_MODES:
            raise ValueError(f"unknown bad_mode {bad_mode!r}")
        if bad_calls is not None and bad_calls < 0:
            raise ValueError("bad_calls must be >= 0")
        self.bad_calls = bad_calls
        self._responses = dict(responses or {})
        self._responder = responder
        self.bad_mode = bad_mode
        self.synthesize = synthesize
        self.calls: list[MockRequest] = []

    def _answer(self, req: MockRequest) -> Any:
        canned = self._responses.get((req.schema.__name__, req.prompt_version))
        if canned is None and self._responder is not None:
            canned = self._responder
        if callable(canned) and not isinstance(canned, BaseModel):
            canned = canned(req)
        if canned is None:
            if not self.synthesize:
                raise MockNotConfigured(
                    f"no canned response for ({req.schema.__name__}, {req.prompt_version}); "
                    "register one (synthesis is off by default)"
                )
            synthesized = _synthesize_model(req.schema)
            if not _valid(req.schema, synthesized):
                raise MockNotConfigured(
                    f"no canned response for ({req.schema.__name__}, {req.prompt_version}) "
                    "and a minimal instance does not validate; register one"
                )
            return synthesized
        if isinstance(canned, BaseModel):
            return canned.model_dump(mode="json", by_alias=True)
        if isinstance(canned, str):
            return json.loads(canned)
        return copy.deepcopy(dict(canned))

    def generate_structured[T: BaseModel](
        self, *, prompt: str, schema: type[T], model: str, prompt_version: str
    ) -> LLMResult[T]:
        req = MockRequest(prompt=prompt, schema=schema, model=model, prompt_version=prompt_version)
        self.calls.append(req)
        data = self._answer(req)
        mode = self.bad_mode
        if self.bad_calls is not None and len(self.calls) > self.bad_calls:
            mode = None
        if mode == "invalid_json":
            full = json.dumps(data, sort_keys=True)
            text = full[: max(len(full) // 2, 1)]
        else:
            if mode is not None:
                bad = _corrupt(data, mode)
                # A numeric field pushed out of its schema range would only test the parser;
                # keep the text corruption and drop the numeric one in that case.
                if mode == "wrong_numbers" and not _valid(schema, bad):
                    bad = _corrupt_strings_only(data)
                data = bad
            text = json.dumps(data, sort_keys=True)
        parsed = _parse(schema, text)
        return LLMResult(
            parsed=parsed,
            model=model,
            latency_ms=0.0,
            api="mock",
            raw_text=text,
            prompt_version=prompt_version,
        )


def _valid(schema: type[BaseModel], data: Any) -> bool:
    try:
        schema.model_validate(data)
    except ValidationError:
        return False
    return True


def _corrupt_strings_only(node: Any, *, key: str = "") -> Any:
    if isinstance(node, dict):
        return {k: _corrupt_strings_only(v, key=k) for k, v in node.items()}
    if isinstance(node, list):
        return [_corrupt_strings_only(v, key=key) for v in node]
    if isinstance(node, str) and not _ID_KEY.search(key):
        return _bump_numbers(node)
    return node


# --------------------------------------------------------------------------- cache


def cache_key(*, prompt_version: str, model: str, cache_input: Any) -> str:
    """SHA-256 over (prompt_version, model, canonical input).

    The three parts are hashed as a JSON array, not concatenated, so ``("a", "bc")`` and
    ``("ab", "c")`` cannot collide.
    """
    return sha256_of([prompt_version, model, cache_input])


@dataclass(frozen=True)
class CacheEntry:
    schema_name: str
    model: str
    prompt_version: str
    raw_text: str


class ResponseCache(Protocol):
    """Storage for checker-passed outputs. ``store/`` may add a DB-backed implementation."""

    def get(self, key: str) -> CacheEntry | None: ...

    def put(self, key: str, entry: CacheEntry) -> None: ...


@dataclass
class InMemoryResponseCache:
    _data: dict[str, CacheEntry] = field(default_factory=dict)

    def get(self, key: str) -> CacheEntry | None:
        return self._data.get(key)

    def put(self, key: str, entry: CacheEntry) -> None:
        self._data[key] = entry

    def __len__(self) -> int:
        return len(self._data)


class CachedLLM:
    """Provider + cache. Misses call the provider; only :meth:`mark_passed` stores.

    The caller still runs the checker on cache hits: it is cheap and keeps one code path.
    """

    def __init__(self, provider: LLMProvider, cache: ResponseCache) -> None:
        self.provider = provider
        self.cache = cache

    def generate[T: BaseModel](
        self,
        *,
        prompt: str,
        schema: type[T],
        model: str,
        prompt_version: str,
        cache_input: BaseModel,
    ) -> LLMResult[T]:
        """Serve a checker-passed hit for this key, else call the provider.

        ``cache_input`` **must be a Pydantic model** holding *everything* the prompt is built
        from (for the briefing: the full fact list with values, sources and ages, plus every
        segment color). The key hashes all of its fields, so a typed model makes it
        impossible to forget one and serve a briefing written for a different situation.
        Anything else raises :class:`TypeError`.
        """
        if not isinstance(cache_input, BaseModel):
            raise TypeError(
                f"cache_input must be a pydantic model, got {type(cache_input).__name__}"
            )
        key = cache_key(prompt_version=prompt_version, model=model, cache_input=cache_input)
        hit = self.cache.get(key)
        if hit is not None and hit.schema_name == schema.__name__:
            try:
                parsed = _parse(schema, hit.raw_text)
            except LLMOutputInvalid:
                log.warning("llm.cache_entry_invalid key=%s; calling provider", key[:12])
            else:
                log.info("llm.cache_hit model=%s prompt_version=%s", model, prompt_version)
                return LLMResult(
                    parsed=parsed,
                    model=hit.model,
                    latency_ms=0.0,
                    api="cache",
                    cached=True,
                    raw_text=hit.raw_text,
                    prompt_version=prompt_version,
                    cache_key=key,
                )
        result = self.provider.generate_structured(
            prompt=prompt, schema=schema, model=model, prompt_version=prompt_version
        )
        return replace(result, cache_key=key)

    def mark_passed(self, result: LLMResult[Any]) -> None:
        """Store a result that passed every check. Hits are not re-stored."""
        if result.cached or result.cache_key is None:
            return
        self.cache.put(
            result.cache_key,
            CacheEntry(
                schema_name=type(result.parsed).__name__,
                model=result.model,
                prompt_version=result.prompt_version,
                raw_text=result.raw_text,
            ),
        )


# --------------------------------------------------------------------------- factory


def get_provider(settings: Settings) -> LLMProvider:
    """``mock`` (default) or ``gemini``. Gemini requires ``GEMINI_API_KEY``."""
    if settings.llm_provider == "mock":
        # Offline demos must show sentences, read PIREPs and answer questions: register the
        # deterministic briefing writer, the rule-based PIREP reader and the Q&A writer.
        # Lazy imports: those modules import this one.
        from skycheck.llm import briefing, pirep_reader, qa

        return MockProvider(
            {
                **briefing.mock_responses(),
                **pirep_reader.mock_responses(),
                **qa.mock_responses(),
            }
        )
    if settings.llm_provider == "gemini":
        key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else ""
        if not key:
            raise LLMConfigError("LLM_PROVIDER=gemini but GEMINI_API_KEY is not set")
        return GeminiProvider(api_key=key)
    raise LLMConfigError(f"unknown llm_provider {settings.llm_provider!r}")
