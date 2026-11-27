"""Deterministic guard for briefings; failed output becomes the plain fact list.

This first M4 slice is deliberately extractive. Each clause must match a cited,
code-generated fact after case, punctuation, copula and exact unit normalization.
It does not pretend to prove arbitrary natural-language paraphrases. Negation,
station names, metric names and word order are retained to prevent fact laundering.
No network, model-based judging, color decisions or operational actions live here.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from skycheck.clock import Clock
from skycheck.contracts import Briefing, BriefingSentence, Color, Fact

log = logging.getLogger("skycheck.llm.checker")

# Comparison precision, not weather thresholds: exact conversions tolerate only
# floating-point representation noise (one millionth of the normalized unit).
NUMBER_TOLERANCE = Decimal("0.000001")
MAX_SENTENCE_CHARS = 1000


class BriefingDraft(BaseModel):
    """Gemini structured output; all constraints are checked again below."""

    model_config = ConfigDict(extra="forbid")
    sentences: list[BriefingSentence] = Field(min_length=4, max_length=6)


@dataclass(frozen=True)
class CheckIssue:
    code: str
    sentence_index: int | None = None


@dataclass(frozen=True)
class CheckResult:
    issues: tuple[CheckIssue, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.issues


@dataclass(frozen=True)
class Quantity:
    start: int
    end: int
    dimension: str
    value: Decimal


class InvalidNumber(ValueError):
    """A number is outside the bounded representation used for briefing prose."""


_UNITS: dict[str, tuple[str, Decimal]] = {
    "mi": ("length", Decimal("1609.344")),
    "mile": ("length", Decimal("1609.344")),
    "miles": ("length", Decimal("1609.344")),
    "ft": ("length", Decimal("0.3048")),
    "foot": ("length", Decimal("0.3048")),
    "feet": ("length", Decimal("0.3048")),
    "m": ("length", Decimal(1)),
    "meter": ("length", Decimal(1)),
    "meters": ("length", Decimal(1)),
    "km": ("length", Decimal(1000)),
    "s": ("duration", Decimal(1)),
    "sec": ("duration", Decimal(1)),
    "seconds": ("duration", Decimal(1)),
    "min": ("duration", Decimal(60)),
    "minutes": ("duration", Decimal(60)),
    "h": ("duration", Decimal(3600)),
    "hours": ("duration", Decimal(3600)),
    "kt": ("speed", Decimal(1852) / Decimal(3600)),
    "kts": ("speed", Decimal(1852) / Decimal(3600)),
    "knots": ("speed", Decimal(1852) / Decimal(3600)),
    "mph": ("speed", Decimal("1609.344") / Decimal(3600)),
    "%": ("probability", Decimal("0.01")),
    "percent": ("probability", Decimal("0.01")),
    "\u00b0": ("angle", Decimal(1)),
    "degrees": ("angle", Decimal(1)),
}
_UNIT_PATTERN = "|".join(re.escape(u) for u in sorted(_UNITS, key=len, reverse=True))
_NUMBER = re.compile(
    r"(?<![\w-])(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:e[+-]?\d+)?)(?![\w-])(?:\s*(?P<unit>" + _UNIT_PATTERN + r")(?!\w))?",
    re.IGNORECASE,
)
_TIME = re.compile(
    r"\b(?:(?P<hour>\d{1,2}):(?P<minute>\d{2})(?:\s*(?:Z|UTC))?"
    r"|(?P<compact>\d{4})Z)\b",
    re.IGNORECASE,
)
_COPULAS = frozenset({"is", "are", "the", "a", "an"})
_UNSAFE_ADVICE = re.compile(
    r"\b(?:safe|clear|go|approved?|proceed|depart|reroute|hold|no[ -]?go|unsafe)\b",
    re.IGNORECASE,
)
_PUNCTUATION = re.compile(r"[.,:!?()\[\]{}\"'\u201c\u201d\u2018\u2019]+")


def _quantities(text: str) -> list[Quantity]:
    if any(char.isnumeric() and char not in "0123456789" for char in text):
        raise InvalidNumber("ambiguous Unicode numeric notation")
    quantities: list[Quantity] = []
    for match in _TIME.finditer(text):
        compact = match["compact"]
        hour = int(compact[:2] if compact else match["hour"])
        minute = int(compact[2:] if compact else match["minute"])
        if hour > 23 or minute > 59:
            continue  # left as unmatched numbers, so validation fails closed
        quantities.append(Quantity(match.start(), match.end(), "time", Decimal(hour * 60 + minute)))
    for match in _NUMBER.finditer(text):
        if any(q.start <= match.start() < q.end for q in quantities):
            continue
        if len(match["value"]) > 512:
            raise InvalidNumber("number representation is too long")
        value = Decimal(match["value"].replace(",", ""))
        if not value.is_finite() or value.adjusted() > 18 or value.adjusted() < -324:
            raise InvalidNumber("number is outside the supported range")
        dimension, multiplier = _UNITS.get((match["unit"] or "").lower(), ("scalar", Decimal(1)))
        quantities.append(Quantity(match.start(), match.end(), dimension, value * multiplier))
    return sorted(quantities, key=lambda q: q.start)


def _value_quantities(fact: Fact) -> list[tuple[str, Decimal]]:
    allowed: list[tuple[str, Decimal]] = []
    for key, value in fact.values.items():
        if isinstance(value, str):
            if key.endswith("_utc"):
                try:
                    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if at.tzinfo is not None:
                    at = at.astimezone(UTC)
                    allowed.append(("time", Decimal(at.hour * 60 + at.minute)))
                continue
            # Identifiers and prose are never numeric evidence, even if they
            # contain digits. Numeric strings require a typed unit suffix.
            if key.rsplit("_", 1)[-1] not in _UNITS:
                continue
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            continue
        if not number.is_finite():
            continue
        if key == "p_below_limits" or key.endswith("_probability"):
            allowed.append(("probability", number))
        unit = key.rsplit("_", 1)[-1]
        dimension, multiplier = _UNITS.get(unit, ("scalar", Decimal(1)))
        allowed.append((dimension, number * multiplier))
    return allowed


def _number_supported(quantity: Quantity, facts: Sequence[Fact]) -> bool:
    return any(
        dimension == quantity.dimension and abs(value - quantity.value) <= NUMBER_TOLERANCE
        for fact in facts
        for dimension, value in _value_quantities(fact)
    )


def _fingerprint(text: str) -> tuple[str, ...]:
    """Keep claim structure; normalize only presentation and exact quantities."""
    text = unicodedata.normalize("NFKC", text).lower().strip()
    for quantity in reversed(_quantities(text)):
        number = quantity.value.quantize(NUMBER_TOLERANCE)
        text = text[: quantity.start] + f" q{quantity.dimension}{number} " + text[quantity.end :]
    # The quantity token contains decimal punctuation too; tokenization removes
    # it consistently on both sides after quantization.
    return tuple(token for token in _PUNCTUATION.sub(" ", text).split() if token not in _COPULAS)


def _clauses(text: str) -> list[str]:
    # A semicolon may join fact clauses; periods split only at sentence boundaries
    # (never a decimal point). This prevents two full sentences in one list item
    # from evading the 4--6 sentence requirement.
    return [part.strip() for part in text.strip().rstrip(".").split(";") if part.strip()]


def _matched_fact_ids(text: str, cited: Sequence[Fact]) -> set[str] | None:
    clauses = _clauses(text)
    if not clauses:
        return None
    matched_ids: set[str] = set()
    for clause in clauses:
        matches = {fact.id for fact in cited if _fingerprint(clause) == _fingerprint(fact.text)}
        if not matches:
            return None
        matched_ids.update(matches)
    return matched_ids


def check_briefing(draft: BriefingDraft, *, facts: Sequence[Fact], color: Color) -> CheckResult:
    """Run the guard; adversarial numeric representations also fail closed."""
    try:
        return _check_briefing(draft, facts=facts, color=color)
    except (ArithmeticError, InvalidNumber):
        return CheckResult((CheckIssue("INVALID_NUMBER"),))


def _check_briefing(draft: BriefingDraft, *, facts: Sequence[Fact], color: Color) -> CheckResult:
    """Recheck even constructed Pydantic objects; never change the code's color.

    A missing-data or missing-prediction fact must be explicitly cited. Unknown
    weather cannot be replaced with measurements from the same affected scope.
    Briefings never issue operational advice, including on green flights.
    """
    issues: list[CheckIssue] = []
    by_id = {fact.id: fact for fact in facts}
    if not facts:
        issues.append(CheckIssue("NO_FACTS"))
    if len(by_id) != len(facts) or any(not f.id.strip() for f in facts):
        issues.append(CheckIssue("INVALID_FACT_IDS"))
    if color not in {"green", "yellow", "red"}:
        issues.append(CheckIssue("INVALID_COLOR"))
    if not 4 <= len(draft.sentences) <= 6:
        issues.append(CheckIssue("SENTENCE_COUNT"))

    required = {
        fact.id
        for fact in facts
        if fact.values.get("rule_id") in {"NO_DATA", "NO_PREDICTION"}
        or fact.values.get("data_state") == "unavailable"
    }
    no_data = [
        f
        for f in facts
        if f.values.get("rule_id") == "NO_DATA"
        or (
            f.values.get("data_state") == "unavailable"
            and f.values.get("rule_id") != "NO_PREDICTION"
        )
    ]
    if no_data and color != "red":
        issues.append(CheckIssue("MISSING_DATA_COLOR"))
    if color == "green" and any(f.values.get("rule_id") == "NO_PREDICTION" for f in facts):
        issues.append(CheckIssue("MISSING_PREDICTION_COLOR"))
    disclosed_ids: set[str] = set()
    for index, sentence in enumerate(draft.sentences):
        text = sentence.text
        if not text.strip() or len(text) > MAX_SENTENCE_CHARS:
            issues.append(CheckIssue("INVALID_TEXT", index))
        if re.search(r"[.!?]\s+[A-Za-z]", text):
            issues.append(CheckIssue("MULTIPLE_SENTENCES", index))
        if not sentence.fact_ids:
            issues.append(CheckIssue("MISSING_CITATION", index))
        if len(set(sentence.fact_ids)) != len(sentence.fact_ids):
            issues.append(CheckIssue("DUPLICATE_CITATION", index))
        if any(fid not in by_id for fid in sentence.fact_ids):
            issues.append(CheckIssue("UNKNOWN_CITATION", index))
        cited = [by_id[fid] for fid in sentence.fact_ids if fid in by_id]
        # Flight status is authoritative code output. Component segment colors
        # may legitimately differ from the worst color of the whole flight.
        if any(
            fact.values.get("color") in {"green", "yellow", "red"}
            and "segment_id" not in fact.values
            and fact.values["color"] != color
            for fact in cited
        ):
            issues.append(CheckIssue("CONTRADICTORY_COLOR", index))
        if _UNSAFE_ADVICE.search(text):
            issues.append(CheckIssue("ACTION_OR_SAFETY_CLAIM", index))
        if any(not _number_supported(q, cited) for q in _quantities(text)):
            issues.append(CheckIssue("UNSUPPORTED_NUMBER", index))
        matched_ids = _matched_fact_ids(text, cited)
        if matched_ids is None:
            issues.append(CheckIssue("UNGROUNDED_CLAIM", index))
        else:
            disclosed_ids.update(matched_ids)
        # A scoped NO_DATA fact blocks old observations for that segment/station.
        # With an unscoped feed failure, all weather observations are withheld.
        for fact in cited:
            if fact.kind not in {"metar", "taf", "pirep", "cwa", "gairmet", "prediction"}:
                continue
            for missing in no_data:
                scopes = ("station_icao", "segment_id")
                same_scope = any(
                    missing.values.get(key) is not None
                    and missing.values.get(key) == fact.values.get(key)
                    for key in scopes
                )
                unscoped = not any(key in missing.values for key in scopes)
                if same_scope or unscoped:
                    issues.append(CheckIssue("WEATHER_WITH_NO_DATA", index))
                    break
    if required - disclosed_ids:
        issues.append(CheckIssue("MISSING_LIMITATION"))
    return CheckResult(tuple(dict.fromkeys(issues)))


def finalize_briefing(
    output: BriefingDraft | str,
    *,
    facts: Sequence[Fact],
    color: Color,
    flight_id: str,
    clock: Clock,
    model: str,
) -> Briefing:
    """Single checked exit: invalid text is discarded, facts stay visible.

    This function makes no provider calls or retries. Callers may re-ask at most
    once outside this helper; each returned response must pass this same gate.
    Log codes only, never the rejected model/user text.
    """
    draft: BriefingDraft | None = None
    try:
        # Reparse model instances too: model_construct and mutable nested lists
        # can otherwise bypass the original Pydantic validation.
        raw = output if isinstance(output, str) else output.model_dump_json()
        draft = BriefingDraft.model_validate_json(raw)
    except (ValidationError, ValueError, TypeError):
        result = CheckResult((CheckIssue("INVALID_SCHEMA"),))
    else:
        result = check_briefing(draft, facts=facts, color=color)
        if any(
            fact.values.get("flight_id") is not None and fact.values["flight_id"] != flight_id
            for fact in facts
        ):
            result = CheckResult((*result.issues, CheckIssue("FOREIGN_FLIGHT_FACT")))
    reason = None
    if not result.passed:
        codes = ", ".join(dict.fromkeys(issue.code for issue in result.issues))
        reason = f"Showing raw facts (briefing failed check: {codes})"
        log.warning("llm.briefing_rejected codes=%s", codes)
    return Briefing(
        flight_id=flight_id,
        generated_at=clock.now(),
        sentences=draft.sentences if draft is not None and result.passed else [],
        facts=list(facts),
        fallback=not result.passed,
        fallback_reason=reason,
        model=model,
    )
