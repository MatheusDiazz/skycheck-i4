"""Safety rule 4, enforced in code after EVERY briefing / Q&A call.

``check_briefing`` re-checks a candidate ``{sentences: [{text, fact_ids}]}`` against the fact
list the model was given and the code-decided colors. It never edits the output: it returns
every reason it found, and the caller falls back to the plain fact list (one re-ask allowed,
then fallback; never loop until it passes).

Checks:

1. sentence count within ``[min_sentences, max_sentences]`` (briefing 4-6, Q&A 1-4);
2. every sentence has text and cites >= 1 fact id, and every cited id exists;
3. every number in the text (digits, decimals, fractions, comma groups, negatives, number
   words, times) matches a ``values`` entry of a fact **that sentence cites**, after unit
   normalization (unit taken from the value key suffix: ``_mi``, ``_ft``, ``_pct``, ...);
   identifiers (station idents, segment / route ids, fact ids, rule ids, ``I-4``,
   ``SIM-1xx``) are removed first so their digits do not count. Integers and decimals must
   equal the value exactly ("3.0" never matches 2.9, so no quote can cross a threshold);
   fractions match at the fact's printed precision ("1/3" for 0.33). When the sentence names
   a station / segment / route / flight, a number must come from a cited fact about the
   ident named closest before it (KGIF numbers from KGIF facts). A unit word ("mi", "feet",
   "%", "min", ...) with no checked number right before it fails ("half a mile", "several
   miles", "a few hundred feet");
4. every station ident / segment / route id a sentence names appears in a fact it cites
   (no claims about things outside the fact list);
5. no wording contradicts the code-decided color ("safe" on red, "no-go" on green, "LAL-TPA
   is green" when code said red) and no decision language at all (the human decides,
   safety rule 6);
6. when the fact list carries NO_DATA evidence, some sentence must say the data is missing,
   and no sentence may make a weather claim about a NO_DATA segment, or name a NO_DATA
   station at all, without saying the data is missing or stale;
7. each item is ONE sentence (more than one terminal ``.``/``!``/``?`` fails).

Known conservative behaviour: negations ("not green") and number words used as pronouns
("one of the stations") fail the check and lead to the fact-list fallback. That is the safe
direction; the prompt tells the model to avoid both.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from skycheck.contracts import Color, Fact, worst
from skycheck.llm.facts import NO_DATA_RULE, is_no_data_fact

# ---------------------------------------------------------------- tolerances & limits
# Integers and decimals in the text must equal a fact value exactly (the abs tolerance only
# absorbs float noise from unit conversion, e.g. 0.72 * 100). Facts are generated with the
# precision we want quoted, so a model that rounds 2.5 mi to "2 mi" or 2.9 mi to "3.0 mi" is
# wrong: any rounding could cross a thresholds.py cut-off.
INT_ABS_TOL = 1e-6

BRIEFING_MIN_SENTENCES = 4
BRIEFING_MAX_SENTENCES = 6
QA_MIN_SENTENCES = 1
QA_MAX_SENTENCES = 4
#: Q&A what-if facts (code-computed scenario); see ``check_briefing(scenario_...)``.
SCENARIO_FACT_PREFIX = "F-WHATIF-"


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- identifiers
_SEGMENT_RE = re.compile(r"\b([A-Z]{3})-([A-Z]{3})\b")  # segment AND route ids
_STATION_RE = re.compile(r"\bK[A-Z]{3}\b")
_FLIGHT_RE = re.compile(r"\bSIM-\d+\b")
_FACT_ID_RE = re.compile(r"\bF-[A-Z0-9]+(?:-[A-Za-z0-9_]+)+")
_STRIP_RES: tuple[re.Pattern[str], ...] = (
    _FACT_ID_RE,
    _FLIGHT_RE,
    re.compile(r"\bI-4\b"),
    _SEGMENT_RE,
    _STATION_RE,
    re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b"),  # rule ids: VIS_LT_3, CEIL_1000_3000
    re.compile(r"\bp\.\s?\d+\b"),  # page citations in threshold sources: "FDOT plan p.26"
)


def _norm_segment(a: str, b: str) -> str:
    return "-".join(sorted((a, b)))


def strip_identifiers(text: str) -> str:
    """Replace identifiers whose digits are not quantities with spaces."""
    for rx in _STRIP_RES:
        text = rx.sub(" ", text)
    return text


# ---------------------------------------------------------------- number extraction
@dataclass(frozen=True)
class NumberToken:
    raw: str
    value: float
    is_int: bool
    unit: str | None  # normalized category: mi ft pct kt deg mph nm min s
    is_fraction: bool = False


@dataclass(frozen=True)
class TimeToken:
    raw: str
    hh: int
    mm: int


_UNIT_RX = (
    r"(?P<unit>%|per\s?cent\b|percent\b|sm\b|miles?\b|mi\b|feet\b|foot\b|ft\b|knots?\b|"
    r"kts?\b|°|degrees?\b|deg\b|mph\b|nm\b|minutes?\b|mins?\b|seconds?\b|secs?\b|s\b)"
)
_UNIT_AFTER = re.compile(r"[\s-]*" + _UNIT_RX, re.IGNORECASE)
_UNIT_CATEGORY: dict[str, str] = {
    "%": "pct",
    "percent": "pct",
    "per cent": "pct",
    "sm": "mi",
    "mi": "mi",
    "mile": "mi",
    "miles": "mi",
    "ft": "ft",
    "feet": "ft",
    "foot": "ft",
    "kt": "kt",
    "kts": "kt",
    "knot": "kt",
    "knots": "kt",
    "°": "deg",
    "deg": "deg",
    "degree": "deg",
    "degrees": "deg",
    "mph": "mph",
    "nm": "nm",
    "min": "min",
    "mins": "min",
    "minute": "min",
    "minutes": "min",
    "s": "s",
    "sec": "s",
    "secs": "s",
    "second": "s",
    "seconds": "s",
}

_AMPM = r"(?:\s*(?P<ampm>[ap])\.?\s?m\b\.?)"
_TIME_RES: tuple[re.Pattern[str], ...] = (
    # 18:30Z, 18:30 UTC, 2:30 p.m., 3:10
    re.compile(r"(?<![\d.:])(?P<hh>\d{1,2}):(?P<mm>\d{2})(?!\d)" + _AMPM + r"?(?:\s?(?:Z|UTC)\b)?"),
    # METAR-style day-hour-minute: 241853Z
    re.compile(r"(?<!\d)\d{2}(?P<hh>\d{2})(?P<mm>\d{2})Z\b"),
    # 1510Z, 1510 UTC
    re.compile(r"(?<!\d)(?P<hh>\d{2})(?P<mm>\d{2})\s?(?:Z|UTC)\b"),
    # 3 p.m., 11am
    re.compile(r"(?<![\d.:])(?P<hh>\d{1,2})" + _AMPM, re.IGNORECASE),
)

_NUMBER_RE = re.compile(
    r"(?<![\d.,/])"
    r"(?:(?P<mw>\d+)\s+(?P<mn>\d+)/(?P<md>\d+)"  # 1 1/2
    r"|(?P<fn>\d+)/(?P<fd>\d+)"  # 1/2
    r"|(?P<comma>\d{1,3}(?:,\d{3})+(?:\.\d+)?)"  # 1,000 / 12,500.5
    r"|(?P<dec>\d*\.\d+)"  # 2.5 / .5
    r"|(?P<int>\d+))"
    r"(?![\d])"
)

_UNITS_WORDS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_SCALE_WORDS: dict[str, int] = {"hundred": 100, "thousand": 1000}
_WORD_RE = re.compile(r"[A-Za-z]+")


def _unit_after(text: str, pos: int) -> str | None:
    m = _UNIT_AFTER.match(text, pos)
    if not m:
        return None
    u = re.sub(r"\s+", " ", m.group("unit").lower())
    return _UNIT_CATEGORY.get(u)


def _to_24h(hh: int, ampm: str | None) -> int:
    if ampm is None:
        return hh
    ampm = ampm.lower()
    if ampm == "a":
        return 0 if hh == 12 else hh
    return hh if hh == 12 else hh + 12


def _extract_times(text: str) -> tuple[list[TimeToken], list[str], str]:
    """Pull times out first (so "18:30" is not read as 18 and 30). Returns the times, the
    reasons for impossible times, and the text with times blanked."""
    times: list[TimeToken] = []
    bad: list[str] = []
    for rx in _TIME_RES:
        out: list[str] = []
        last = 0
        for m in rx.finditer(text):
            groups = m.groupdict()
            hh = _to_24h(int(groups["hh"]), groups.get("ampm"))
            mm = int(groups.get("mm") or 0)
            raw = m.group(0).strip()
            if hh > 23 or mm > 59:
                bad.append(f"impossible time {raw!r}")
            else:
                times.append(TimeToken(raw, hh, mm))
            out.append(text[last : m.start()])
            out.append(" " * (m.end() - m.start()))
            last = m.end()
        out.append(text[last:])
        text = "".join(out)
    return times, bad, text


def _extract_digit_numbers(text: str) -> list[NumberToken]:
    toks: list[NumberToken] = []
    for m in _NUMBER_RE.finditer(text):
        g = m.groupdict()
        frac = False
        if g["mw"] is not None:
            den = int(g["md"]) or 1
            value, is_int, frac = int(g["mw"]) + int(g["mn"]) / den, False, True
        elif g["fn"] is not None:
            den = int(g["fd"]) or 1
            value, is_int, frac = int(g["fn"]) / den, False, True
        elif g["comma"] is not None:
            s = g["comma"].replace(",", "")
            value, is_int = float(s), "." not in s
        elif g["dec"] is not None:
            value, is_int = float(g["dec"]), False
        else:
            value, is_int = float(g["int"]), True
        start = m.start()
        # A minus sign counts only when it is not a hyphen inside a word or range ("3-5").
        if start > 0 and text[start - 1] == "-" and (start < 2 or not text[start - 2].isalnum()):
            value = -value
        toks.append(NumberToken(m.group(0), value, is_int, _unit_after(text, m.end()), frac))
    return toks


def _extract_word_numbers(text: str) -> list[NumberToken]:
    toks: list[NumberToken] = []
    words = list(_WORD_RE.finditer(text))
    i = 0
    while i < len(words):
        w = words[i].group(0).lower()
        if w not in _UNITS_WORDS and w not in _SCALE_WORDS:
            i += 1
            continue
        total, current, j = 0, 0, i
        end = words[i].end()
        after_scale = False
        while j < len(words):
            wj = words[j].group(0).lower()
            if wj in _UNITS_WORDS:
                current += _UNITS_WORDS[wj]
                after_scale = False
            elif wj in _SCALE_WORDS:
                after_scale = True
                scale = _SCALE_WORDS[wj]
                if scale == 1000:
                    total += (current or 1) * 1000
                    current = 0
                else:
                    current = (current or 1) * scale
            elif (  # "one hundred and five"; not "twenty and sixty"
                wj == "and"
                and after_scale
                and j + 1 < len(words)
                and words[j + 1].group(0).lower() in _UNITS_WORDS
            ):
                j += 1
                continue
            else:
                break
            end = words[j].end()
            j += 1
        raw = text[words[i].start() : end]
        toks.append(NumberToken(raw, float(total + current), True, _unit_after(text, end)))
        i = j
    return toks


# Unit words that must always follow a checked number.
_BARE_UNIT = re.compile(
    r"(?<![A-Za-z_])(?P<unit>%|per\s?cent\b|percent\b|sm\b|miles?\b|mi\b|feet\b|foot\b|"
    r"ft\b|knots?\b|kts?\b|°|degrees?\b|deg\b|mph\b|nm\b|minutes?\b|mins?\b)",
    re.IGNORECASE,
)
# Vague quantity words: a unit after them is never a checked number.
_VAGUE = frozenset(
    {
        "a",
        "an",
        "half",
        "quarter",
        "couple",
        "few",
        "several",
        "dozen",
        "dozens",
        "many",
        "some",
        "more",
        "less",
        "fewer",
        "multiple",
        "numerous",
        "hundreds",
        "thousands",
    }
)


def _unchecked_units(text: str) -> list[str]:
    """Reasons for unit words that do not follow a checked number.

    A digit right before the unit is fine (that number is checked). A number word right
    before it is fine unless a vague word sits in the three words before ("a few hundred
    feet", "a thousand feet"). Anything else fails ("half a mile", "several miles").
    """
    bad: list[str] = []
    for m in _BARE_UNIT.finditer(text):
        before = text[: m.start()].rstrip(" \t-")
        unit = m.group("unit")
        if before and before[-1].isdigit():
            continue
        words = [w.lower() for w in _WORD_RE.findall(before)[-3:]]
        if any(w in _VAGUE for w in words):
            bad.append(f"vague quantity before {unit!r}")
        elif not (
            words
            and before.lower().endswith(words[-1])
            and (words[-1] in _UNITS_WORDS or words[-1] in _SCALE_WORDS)
        ):
            bad.append(f"unit {unit!r} without a checked number")
    return bad


def extract_quantities(
    text: str, identifiers: Iterable[str] = ()
) -> tuple[list[NumberToken], list[TimeToken], list[str]]:
    """Every quantity a sentence states: numbers (with unit category), times, and reasons for
    unparseable ones. Identifiers (built-in patterns plus ``identifiers``, e.g. a cited CWA
    id "ZJX-101") are removed first."""
    cleaned = _FACT_ID_RE.sub(" ", text)  # first: other idents may sit inside fact ids
    for ident in sorted(set(identifiers), key=len, reverse=True):
        cleaned = cleaned.replace(ident, " ")
    cleaned = strip_identifiers(cleaned)
    times, bad, cleaned = _extract_times(cleaned)
    # "½", "²", full-width digits...: refuse rather than guess their value.
    odd = sorted({ch for ch in cleaned if ch.isnumeric() and ch not in "0123456789"})
    if odd:
        bad.append(f"non-ASCII numeral(s) {''.join(odd)!r}")
    bad += _unchecked_units(cleaned)
    nums = _extract_digit_numbers(cleaned) + _extract_word_numbers(cleaned)
    return nums, times, bad


# ---------------------------------------------------------------- fact value candidates
_TIME_VALUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?P<hh>\d{1,2}):(?P<mm>\d{2})\s?Z?$"),
    re.compile(r"^\d{2}(?P<hh>\d{2})(?P<mm>\d{2})Z$"),
    re.compile(r"^(?P<hh>\d{2})(?P<mm>\d{2})Z$"),
)


def _key_category(key: str) -> str | None:
    k = key.lower()
    if k.endswith("_pct") or k.endswith("percent"):
        return "pct"
    if k in ("probability", "p_below_limits") or k.endswith(("_probability", "_prob")):
        return "ratio"
    for suffix, cat in (
        ("_mi", "mi"),
        ("_ft", "ft"),
        ("_kt", "kt"),
        ("_deg", "deg"),
        ("_mph", "mph"),
        ("_nm", "nm"),
        ("_min", "min"),
        ("_s", "s"),
    ):
        if k.endswith(suffix):
            return cat
    if "minutes" in k:
        return "min"
    return None


def _as_float(v: float | str) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    try:
        return float(v.replace(",", ""))
    except ValueError:
        return None


def _as_time(v: float | str) -> tuple[int, int] | None:
    if not isinstance(v, str):
        return None
    for rx in _TIME_VALUE_RES:
        m = rx.match(v.strip())
        if m:
            return int(m.group("hh")), int(m.group("mm"))
    return None


def _number_candidates(facts: Iterable[Fact]) -> list[tuple[float, str | None]]:
    out: list[tuple[float, str | None]] = []
    for f in facts:
        for key, v in f.values.items():
            if _as_time(v) is not None:
                continue
            x = _as_float(v)
            if x is None:
                continue
            cat = _key_category(key)
            if cat == "pct":
                out += [(x, "pct"), (x / 100, "ratio")]
            elif cat == "ratio":
                out += [(x, "ratio"), (x * 100, "pct")]
            else:
                out.append((x, cat))
    return out


_IDENT_VALUE_RE = re.compile(r"^(?=[^\s]*[A-Za-z])(?=[^\s]*\d)[A-Za-z0-9+_-]{3,}$")


def _identifier_values(facts: Iterable[Fact]) -> set[str]:
    """String values of cited facts that are identifiers with digits ("ZJX-101", "SIM-102"),
    not quantities: no whitespace, letters and digits, and not a time."""
    return {
        v
        for f in facts
        for v in f.values.values()
        if isinstance(v, str) and _as_time(v) is None and _IDENT_VALUE_RE.match(v)
    }


def _time_candidates(facts: Iterable[Fact]) -> set[tuple[int, int]]:
    return {t for f in facts for v in f.values.values() if (t := _as_time(v)) is not None}


def _decimals(c: float) -> int:
    """Printed precision of a fact value (2.9 -> 1, 0.25 -> 2, 3 -> 0)."""
    txt = f"{c:.6f}".rstrip("0")
    return len(txt.split(".", 1)[1]) if "." in txt else 0


def _value_matches(tok: NumberToken, c: float) -> bool:
    tol = INT_ABS_TOL * max(1.0, abs(c))
    if not tok.is_fraction:  # integers and decimals: exact ("3.0" == 3, never 2.9)
        return abs(tok.value - c) <= tol
    # "1/3" for 0.33, "1 1/2" for 1.5: equal at the fact's printed precision; for an
    # integer value the fraction must be exact.
    d = _decimals(c)
    if d == 0:
        return abs(tok.value - c) <= tol
    return abs(tok.value - c) < 0.5 * 10.0**-d + tol


def _number_ok(tok: NumberToken, cands: Sequence[tuple[float, str | None]]) -> bool:
    for c, cat in cands:
        if tok.unit is not None and cat != tok.unit:
            continue
        if _value_matches(tok, c):
            return True
    return False


# ---------------------------------------------------------------- wording
def _phrases(*words: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.IGNORECASE)


# Wording that contradicts a yellow (and therefore also a red) color.
_YELLOW_FORBIDDEN = _phrases(
    r"safe(?:ly)?",
    r"clear to go",
    r"good to go",
    r"go ahead",
    r"no concerns?",
    r"all clear",
    r"no issues?",
    r"nothing to worry about",
    r"green light",
    r"clear(?:ed)? for (?:departure|takeoff|launch|flight)",
    r"vfr",
    r"fine",
    r"clear skies",
    r"(?:skies|sky) (?:are |is |look |looks )?clear",
    r"current",
    r"good (?:conditions|visibility|weather)",
    r"no (?:weather|hazards?)",
    r"(?:is|are|looks?|remains?|stays?|it's|its) clear",
    r"clear (?:conditions|weather|air|of (?:weather|storms?|hazards?))",
)
# Additional wording forbidden on red.
_RED_FORBIDDEN = _phrases(
    r"approv(?:e|ed|al|ing)",
    r"(?:vfr )?conditions (?:are|look) (?:fine|good|ok|okay)",
    r"(?:fine|ok|okay) to (?:fly|go|depart)",
    r"go for (?:departure|launch|takeoff)",
)
# Wording that contradicts green.
_GREEN_FORBIDDEN = _phrases(r"no-go", r"no go", r"unsafe", r"not safe", r"do not fly", r"dangerous")
# Decision language, forbidden on every color (safety rule 6: the human decides).
_DECISION = re.compile(
    r"\b(?:you|we|i|dispatch(?:er)?s?)\s+(?:should|must|need to|ought to|can|may)\s+"
    r"(?:not\s+)?(?:approve|hold|go|fly|depart|launch|cancel|reroute|delay|proceed)\b"
    r"|\brecommend(?:s|ed|ing|ation)?\b"
    r"|\b(?:suggest|advise)(?:s|d)?\s+(?:approv|hold|delay|cancel|go)\w*"
    r"|\b(?:should|must)\s+(?:not\s+)?be\s+(?:approved|held|cancell?ed|delayed|rerouted)\b"
    r"|\b(?:approve|hold|cancel|delay)\s+(?:this|the)\s+flight\b"
    r"|\b(?:is|are)\s+a\s+(?:go|no-go)\b",
    re.IGNORECASE,
)
_COLOR_WORD = re.compile(r"\b(green|yellow|amber|red)\b", re.IGNORECASE)
_COLOR_OF: dict[str, Color] = {
    "green": "green",
    "yellow": "yellow",
    "amber": "yellow",
    "red": "red",
}
_FLIGHT_WORD = re.compile(r"\bflight\b", re.IGNORECASE)
_MISSING_WORDING = re.compile(
    r"\b(?:no data|missing|stale|unavailable|not available|outdated|out of date|too old|"
    r"no (?:recent|current|usable) (?:data|reports?|observations?|metars?))\b|NO_DATA",
    re.IGNORECASE,
)
_WEATHER_WORDING = _phrases(
    r"visibility",
    r"ceilings?",
    r"clouds?",
    r"overcast",
    r"broken",
    r"scattered",
    r"m?vfr",
    r"l?ifr",
    r"rain",
    r"showers?",
    r"thunderstorms?",
    r"storms?",
    r"fog",
    r"mist",
    r"haze",
    r"winds?",
    r"gusts?",
    r"skies",
    r"sky",
)


@dataclass(frozen=True)
class _Anchor:
    pos: int
    color: Color
    is_segment: bool


def _anchors(text: str, flight_color: Color, segment_colors: Mapping[str, Color]) -> list[_Anchor]:
    out: list[_Anchor] = []
    for m in _SEGMENT_RE.finditer(text):
        seg = _norm_segment(m.group(1), m.group(2))
        if seg in segment_colors:
            out.append(_Anchor(m.start(), segment_colors[seg], True))
        else:  # a route id ("ORL-TPA") speaks for the flight
            out.append(_Anchor(m.start(), flight_color, False))
    for rx in (_FLIGHT_RE, _FLIGHT_WORD):
        out += [_Anchor(m.start(), flight_color, False) for m in rx.finditer(text)]
    return sorted(out, key=lambda a: a.pos)


def _color_contradictions(
    text: str, flight_color: Color, segment_colors: Mapping[str, Color]
) -> list[str]:
    """Each color word must equal the code color of what it describes: the segment ids named
    since the previous color word (or, if none, the next one named), else the flight."""
    reasons: list[str] = []
    anchors = _anchors(text, flight_color, segment_colors)
    prev = -1
    for m in _COLOR_WORD.finditer(text):
        word = m.group(1).lower()
        said = _COLOR_OF[word]
        group = [a for a in anchors if prev < a.pos < m.start()]
        if not group:
            nxt = [a for a in anchors if a.pos > m.start()]
            group = nxt[:1]
        segs = [a for a in group if a.is_segment]
        expected = {a.color for a in (segs or group)} or {flight_color}
        wrong = expected - {said}
        if wrong:
            reasons.append(f"says {word!r} but code-decided color is {'/'.join(sorted(wrong))}")
        prev = m.end()
    return reasons


_WOULD = re.compile(r"\bwould\b", re.IGNORECASE)
# Present-time words: a what-if sentence must not read as a statement about now.
_PRESENT = re.compile(
    r"\b(?:now|right now|currently|at present|at the moment|today|presently|as of now)\b",
    re.IGNORECASE,
)
# A color stated as a hypothetical: "would be GREEN", "would turn yellow", "would stay red".
_HYPO_COLOR = re.compile(
    r"\bwould\s+(?:be|turn|stay|remain|become|go)\s+(?:\w+\s+)?"
    r"(?P<color>green|yellow|amber|red)\b",
    re.IGNORECASE,
)


def _norm_colors(colors: Mapping[str, Color] | None) -> dict[str, Color]:
    return {
        _norm_segment(*k.split("-", 1)) if "-" in k else k: v for k, v in (colors or {}).items()
    }


def _mentioned_segments(text: str) -> list[str]:
    return [_norm_segment(m.group(1), m.group(2)) for m in _SEGMENT_RE.finditer(text)]


def _blob(f: Fact) -> str:
    return " ".join([f.id, f.text, f.source, *(str(v) for v in f.values.values())])


_STATION_VALUE = re.compile(r"^K[A-Z]{3}$")


def _no_data_stations(facts: Iterable[Fact]) -> set[str]:
    """Stations with NO_DATA evidence: non-fresh freshness facts, segments' missing lists."""
    out: set[str] = set()
    for f in facts:
        if f.kind == "freshness" and is_no_data_fact(f):
            st = f.values.get("station")
            if isinstance(st, str):
                out.add(st)
            else:
                out.update(_STATION_RE.findall(f.id.replace("F-FRESH-", " ")))
        miss = f.values.get("missing_stations")
        if isinstance(miss, str):
            out.update(x for x in miss.split() if _STATION_VALUE.match(x))
    return out


_TERMINAL = re.compile(r"[.!?]+(?=\s|$)")
_OWNER_RE = re.compile(r"\bK[A-Z]{3}\b|\b[A-Z]{3}-[A-Z]{3}\b")


def _owned_chunks(text: str) -> list[tuple[str | None, str]]:
    """Split a sentence at every named ident. Each chunk is owned by the ident it starts
    with; the text before the first ident belongs to the first ident (None if none)."""
    scan = _FACT_ID_RE.sub(lambda m: " " * len(m.group(0)), text)
    marks = list(_OWNER_RE.finditer(scan))
    if not marks:
        return [(None, text)]
    out: list[tuple[str | None, str]] = []
    if marks[0].start() > 0:
        out.append((marks[0].group(0), text[: marks[0].start()]))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(0), text[m.start() : end]))
    return out


def _about(f: Fact, ident: str) -> bool:
    b = _blob(f)
    if "-" in ident:
        a, c = ident.split("-", 1)
        return f"{a}-{c}" in b or f"{c}-{a}" in b
    return ident in b


def _owner_pool(cited: Sequence[Fact], owner: str) -> list[Fact]:
    """Cited facts a number after ``owner`` may come from: facts about that station
    (segment), plus facts about no station (segment) at all, such as a CWA or the flight.
    A number after "KGIF" can therefore never come from a fact about KLAL only."""
    kind = _SEGMENT_RE if "-" in owner else _STATION_RE
    return [f for f in cited if _about(f, owner) or not kind.search(_FACT_ID_RE.sub(" ", _blob(f)))]


def _no_data_segments(facts: Iterable[Fact]) -> set[str]:
    segs: set[str] = set()
    for f in facts:
        seg = f.values.get("segment_id")
        if not isinstance(seg, str):
            continue
        if f.values.get("rule_id") == NO_DATA_RULE or f.values.get("missing_stations"):
            segs.add(seg)
    return segs


# ---------------------------------------------------------------- the check
def _sentence_parts(s: Any) -> tuple[Any, Any]:
    if isinstance(s, Mapping):
        return s.get("text"), s.get("fact_ids")
    return getattr(s, "text", None), getattr(s, "fact_ids", None)


def check_briefing(
    sentences: Sequence[Any],
    facts: Sequence[Fact],
    flight_color: Color,
    segment_colors: Mapping[str, Color] | None = None,
    *,
    min_sentences: int = BRIEFING_MIN_SENTENCES,
    max_sentences: int = BRIEFING_MAX_SENTENCES,
    no_data: bool | None = None,
    scenario_flight_color: Color | None = None,
    scenario_segment_colors: Mapping[str, Color] | None = None,
    scenario_prefix: str = SCENARIO_FACT_PREFIX,
) -> CheckResult:
    """Check candidate sentences (``BriefingSentence`` or ``{"text", "fact_ids"}`` dicts).

    ``segment_colors`` maps segment ids (alphabetical) to code-decided colors. ``no_data``
    forces the "data missing" requirement; by default it is derived from the facts (any
    NO_DATA rule fact or stale/missing/incomplete freshness fact). Returns every reason.

    Q&A what-if: when ``scenario_flight_color`` is given, a sentence that cites any fact
    whose id starts with ``scenario_prefix`` (``F-WHATIF-``) is checked against the
    code-computed *scenario* colors instead of the current ones. It must cite only what-if
    facts, contain "would", and state every color inside a hypothetical construction
    ("would be GREEN"); forbidden and decision wording is checked against the worse of the
    current and scenario colors. Every other sentence is checked against the current colors.
    """
    seg_colors = _norm_colors(segment_colors)
    sc_colors = _norm_colors(scenario_segment_colors)
    by_id = {f.id: f for f in facts}
    reasons: list[str] = []

    n = len(sentences)
    if not min_sentences <= n <= max_sentences:
        reasons.append(f"{n} sentences; need {min_sentences}-{max_sentences}")

    nd_segments = _no_data_segments(facts)
    nd_stations = _no_data_stations(facts)
    needs_missing = no_data if no_data is not None else any(is_no_data_fact(f) for f in facts)
    mentions_missing = False

    for i, s in enumerate(sentences, start=1):
        text, ids = _sentence_parts(s)
        tag = f"sentence {i}"
        if not isinstance(text, str) or not text.strip():
            reasons.append(f"{tag}: empty or missing text")
            continue
        if not isinstance(ids, list | tuple) or not all(isinstance(x, str) for x in ids):
            reasons.append(f"{tag}: fact_ids is not a list of strings")
            ids = []
        if not ids:
            reasons.append(f"{tag}: cites no fact id")
        unknown = [x for x in ids if x not in by_id]
        if unknown:
            reasons.append(f"{tag}: unknown fact id(s) {', '.join(unknown)}")
        cited = [by_id[x] for x in ids if x in by_id]

        # 7. one sentence per item
        if len(_TERMINAL.findall(text.strip())) > 1:
            reasons.append(f"{tag}: more than one sentence in one item")

        # 3. numbers and times, each against the cited facts about the ident it follows
        idents = _identifier_values(cited)
        for owner, chunk in _owned_chunks(text):
            pool = list(cited)
            if owner is not None and any(_about(f, owner) for f in cited):
                pool = _owner_pool(cited, owner)
            nums, times, bad = extract_quantities(chunk, idents)
            reasons += [f"{tag}: {b}" for b in bad]
            cands = _number_candidates(pool)
            where = f" about {owner}" if owner is not None and len(pool) < len(cited) else ""
            for tok in nums:
                if not _number_ok(tok, cands):
                    unit = f" ({tok.unit})" if tok.unit else ""
                    reasons.append(f"{tag}: number {tok.raw!r}{unit} not in cited facts{where}")
            tcands = _time_candidates(pool)
            for t in times:
                if (t.hh, t.mm) not in tcands:
                    reasons.append(f"{tag}: time {t.raw!r} not in cited facts{where}")

        # Fact ids quoted inline ("F-SEG-LAL-TPA-...") must not read as idents or wording.
        text = _FACT_ID_RE.sub(" ", text)

        # 4. named idents must come from cited facts
        blobs = " ".join(_blob(f) for f in cited)
        for st in dict.fromkeys(_STATION_RE.findall(text)):
            if st not in blobs:
                reasons.append(f"{tag}: names {st} but no cited fact mentions it")
        for m in _SEGMENT_RE.finditer(text):
            a, b = m.group(1), m.group(2)
            if f"{a}-{b}" not in blobs and f"{b}-{a}" not in blobs:
                reasons.append(f"{tag}: names {m.group(0)} but no cited fact mentions it")

        # 5. wording vs. code-decided color (current, or the code-computed what-if)
        fc, segc = flight_color, seg_colors
        mentioned = _mentioned_segments(text)
        ctx = worst(fc, *(segc[x] for x in mentioned if x in segc))
        if scenario_flight_color is not None and any(x.startswith(scenario_prefix) for x in ids):
            # A what-if sentence: only what-if facts, only hypothetical color statements,
            # colors checked against the scenario, wording against the worse of both.
            fc, segc = scenario_flight_color, sc_colors
            if any(not x.startswith(scenario_prefix) for x in ids):
                reasons.append(f"{tag}: mixes what-if and current facts in one sentence")
            if not _WOULD.search(text):
                reasons.append(f"{tag}: cites a what-if fact but is not worded as one")
            if m3 := _PRESENT.search(text):
                reasons.append(f"{tag}: what-if sentence says {m3.group(0)!r} (reads as now)")
            hypo = {m.start("color") for m in _HYPO_COLOR.finditer(text)}
            for m in _COLOR_WORD.finditer(text):
                if m.start() not in hypo:
                    reasons.append(
                        f"{tag}: color {m.group(1)!r} in a what-if sentence is not stated as "
                        'a hypothetical ("would be ...")'
                    )
            ctx = worst(ctx, fc, *(segc[x] for x in mentioned if x in segc))
        if ctx in ("yellow", "red") and (m2 := _YELLOW_FORBIDDEN.search(text)):
            reasons.append(f"{tag}: {m2.group(0)!r} contradicts code-decided {ctx}")
        if ctx == "red" and (m2 := _RED_FORBIDDEN.search(text)):
            reasons.append(f"{tag}: {m2.group(0)!r} contradicts code-decided red")
        if ctx == "green" and (m2 := _GREEN_FORBIDDEN.search(text)):
            reasons.append(f"{tag}: {m2.group(0)!r} contradicts code-decided green")
        if m2 := _DECISION.search(text):
            reasons.append(f"{tag}: decision language {m2.group(0)!r} (the human decides)")
        reasons += [f"{tag}: {r}" for r in _color_contradictions(text, fc, segc)]

        # 6. missing data
        says_missing = bool(_MISSING_WORDING.search(text))
        mentions_missing = mentions_missing or says_missing
        if not says_missing:
            for st in dict.fromkeys(_STATION_RE.findall(text)):
                if st in nd_stations:
                    reasons.append(
                        f"{tag}: names {st}, which has NO_DATA, without saying the data is "
                        "missing or stale"
                    )
        if not says_missing and _WEATHER_WORDING.search(text):
            for seg in dict.fromkeys(mentioned):
                if seg in nd_segments:
                    reasons.append(
                        f"{tag}: weather claim about {seg}, which has NO_DATA, without "
                        "saying the data is missing"
                    )

    if needs_missing and not mentions_missing:
        reasons.append("data is missing or stale but no sentence says so")

    return CheckResult(ok=not reasons, reasons=reasons)
