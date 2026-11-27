"""llm/checker.py: one test per failure mode of safety rule 4, plus pass cases."""

from __future__ import annotations

from datetime import datetime

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from skycheck.contracts import BriefingSentence, Color, Fact
from skycheck.core import fact_ids
from skycheck.llm import checker as C
from skycheck.llm import facts as F
from tests.llm import briefing_fixtures as fx

T0 = fx.T0
SEG_COLORS: dict[str, Color] = {"LAL-TPA": "red", "LAL-STX": "green"}

FLIGHT = F.flight_status_id("SIM-102", T0)
SEG_LT = F.segment_status_id("LAL-TPA", T0)
SEG_LS = F.segment_status_id("LAL-STX", T0)
METAR_KLAL = fact_ids.metar("KLAL", fx.KLAL_AT)
METAR_KTPA = fact_ids.metar("KTPA", fx.KTPA_AT)
RULE_VIS = fact_ids.rule("LAL-TPA", "VIS_LT_3", T0)
RULE_PB = fact_ids.rule("LAL-TPA", "P_BELOW_GT_60", T0)
RULE_TS = fact_ids.rule("LAL-TPA", "TS_WITHIN_20", T0)
PRED = fact_ids.prediction("LAL-TPA", T0)
CWA = fact_ids.hazard("cwa", "ZJX-101")
TIME_LT = fact_ids.timing("SIM-102", "LAL-TPA")


def flight_facts() -> list[Fact]:
    st_ = [s for s in fx.statuses() if s.segment_id in ("LAL-TPA", "LAL-STX")]
    return F.facts_for_flight(fx.cycle(), fx.flight(), st_)


FACTS = flight_facts()


def s(text: str, *ids: str) -> dict[str, object]:
    return {"text": text, "fact_ids": list(ids)}


VALID = [
    s("SIM-102 is red because LAL-TPA is red at 18:30Z.", FLIGHT, SEG_LT),
    s(
        "KLAL visibility is 2 mi with a ceiling of 800 ft and +TSRA at 18:15Z, below the "
        "3 mi minimum.",
        METAR_KLAL,
        RULE_VIS,
    ),
    s(
        "The model gives LAL-TPA a 72% chance of below-limits conditions, above the 60% limit.",
        PRED,
        RULE_PB,
    ),
    s(
        "CWA ZJX-101 puts a thunderstorm area 12 mi from LAL-TPA until 20:00Z, inside the "
        "20 mi limit.",
        RULE_TS,
        CWA,
    ),
    s("SIM-102 enters LAL-TPA at 18:42Z, 2 min after departure.", TIME_LT),
    s("LAL-STX is green at 18:30Z with KTPA visibility 10 mi.", SEG_LS, METAR_KTPA),
]


def check(sentences: list[dict[str, object]], **kw: object) -> C.CheckResult:
    return C.check_briefing(sentences, FACTS, "red", SEG_COLORS, **kw)  # type: ignore[arg-type]


def with_sentence(text: str, *ids: str) -> list[dict[str, object]]:
    """VALID with sentence 2 replaced."""
    out = list(VALID)
    out[1] = s(text, *ids)
    return out


def assert_fails(result: C.CheckResult, fragment: str) -> None:
    assert not result.ok
    assert any(fragment in r for r in result.reasons), result.reasons


# ---------------------------------------------------------------- pass cases
def test_valid_briefing_passes() -> None:
    r = check(VALID)
    assert r.ok, r.reasons
    assert r.reasons == []


def test_accepts_briefing_sentence_models() -> None:
    models = [BriefingSentence.model_validate(x) for x in VALID[:4]]
    assert C.check_briefing(models, FACTS, "red", SEG_COLORS).ok


def test_qa_bounds_allow_one_sentence() -> None:
    r = check(VALID[:1], min_sentences=C.QA_MIN_SENTENCES, max_sentences=C.QA_MAX_SENTENCES)
    assert r.ok, r.reasons
    assert not check(
        VALID[:5], min_sentences=C.QA_MIN_SENTENCES, max_sentences=C.QA_MAX_SENTENCES
    ).ok


# ---------------------------------------------------------------- structure
def test_too_few_sentences() -> None:
    assert_fails(check(VALID[:3]), "3 sentences; need 4-6")


def test_too_many_sentences() -> None:
    assert_fails(check([*VALID, VALID[0]]), "7 sentences; need 4-6")


def test_uncited_sentence() -> None:
    assert_fails(check(with_sentence("KLAL visibility is 2 mi.")), "cites no fact id")


def test_unknown_fact_id() -> None:
    r = check(with_sentence("KLAL visibility is 2 mi.", METAR_KLAL, "F-METAR-KXXX-1"))
    assert_fails(r, "unknown fact id(s) F-METAR-KXXX-1")


def test_malformed_sentences() -> None:
    bad: list[dict[str, object]] = [
        {"text": "", "fact_ids": [FLIGHT]},
        {"fact_ids": [FLIGHT]},
        {"text": "SIM-102 is red.", "fact_ids": "F-FLIGHT"},
        {"text": "SIM-102 is red.", "fact_ids": [3]},
    ]
    r = check(bad)
    assert_fails(r, "sentence 1: empty or missing text")
    assert_fails(r, "sentence 2: empty or missing text")
    assert_fails(r, "sentence 3: fact_ids is not a list of strings")
    assert_fails(r, "sentence 4: fact_ids is not a list of strings")


def test_all_reasons_are_returned() -> None:
    r = check([s("KLAL visibility is 4 mi and safe.")])
    assert len(r.reasons) >= 4  # count, uncited, wrong number, "safe" on red
    assert_fails(r, "1 sentences")
    assert_fails(r, "cites no fact id")
    assert_fails(r, "number '4'")
    assert_fails(r, "'safe'")


# ---------------------------------------------------------------- numbers
def test_wrong_number() -> None:
    assert_fails(check(with_sentence("KLAL visibility is 4 mi.", METAR_KLAL)), "number '4' (mi)")


def test_number_word() -> None:
    assert_fails(
        check(with_sentence("KLAL visibility is three miles.", METAR_KLAL)),
        "number 'three' (mi)",
    )
    ok = check(with_sentence("KLAL visibility is two miles with eight hundred feet.", METAR_KLAL))
    assert ok.ok, ok.reasons


def test_compound_number_words() -> None:
    nums, _, _ = C.extract_quantities("three thousand five hundred feet and twenty-one and sixty")
    assert [(n.value, n.unit) for n in nums] == [(3500, "ft"), (21, None), (60, None)]
    nums, _, _ = C.extract_quantities("one hundred and five knots")
    assert [(n.value, n.unit) for n in nums] == [(105, "kt")]


def test_number_from_uncited_fact() -> None:
    # 3 mi is the VIS_LT_3 threshold, but that rule fact is not cited here.
    assert_fails(
        check(with_sentence("KLAL visibility is 2 mi, below the 3 mi minimum.", METAR_KLAL)),
        "number '3' (mi)",
    )


@pytest.mark.parametrize(
    "text",
    [
        "KLAL visibility is 2 miles with a ceiling of 800 feet.",
        "KLAL reports 2 SM visibility under an 800-foot ceiling.",
        "KLAL visibility 2.0 mi, ceiling 800 ft.",
    ],
)
def test_unit_normalization_pass(text: str) -> None:
    r = check(with_sentence(text, METAR_KLAL))
    assert r.ok, r.reasons


def test_unit_mismatch_fails() -> None:
    assert_fails(check(with_sentence("KLAL ceiling 2 ft.", METAR_KLAL)), "number '2' (ft)")
    assert_fails(check(with_sentence("KLAL visibility 800 mi.", METAR_KLAL)), "number '800'")


def _fact(values: dict[str, float | str], fid: str = "F-X-1") -> Fact:
    return Fact(
        id=fid,
        kind="metar",
        text="test fact",
        values=values,
        source="test",
        observed_at=T0,
        sim=False,
    )


def _one(text: str, values: dict[str, float | str], color: Color = "yellow") -> C.CheckResult:
    return C.check_briefing(
        [s(text, "F-X-1")], [_fact(values)], color, min_sentences=1, max_sentences=4
    )


@pytest.mark.parametrize(
    "text",
    ["Visibility 1 1/2 mi.", "Visibility 1.5 miles.", "Visibility 1.5SM.", "Visibility 3/2 mi."],
)
def test_fractions_pass(text: str) -> None:
    r = _one(text, {"visibility_mi": 1.5})
    assert r.ok, r.reasons


def test_fraction_wrong_fails() -> None:
    assert not _one("Visibility 1/2 mi.", {"visibility_mi": 1.5}).ok
    assert _one("Visibility 1/2SM.", {"visibility_mi": 0.5}).ok


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("A 72% chance.", {"probability_pct": 72}),
        ("A 72 percent chance.", {"probability_pct": 72}),
        ("A probability of 0.72.", {"probability_pct": 72}),
        ("A 72% chance.", {"p_below_limits": 0.72}),
        ("A probability of 0.72.", {"p_below_limits": 0.72}),
    ],
)
def test_percent_probability_pass(text: str, values: dict[str, float | str]) -> None:
    r = _one(text, values)
    assert r.ok, r.reasons


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("A 70% chance.", {"probability_pct": 72}),  # integers are exact
        ("A probability of 0.6.", {"p_below_limits": 0.72}),
        ("A probability of 0.7.", {"p_below_limits": 0.72}),  # decimals are exact (review)
        ("A 0.72% chance.", {"p_below_limits": 0.72}),  # 0.72 % is not 72 %
    ],
)
def test_percent_probability_fail(text: str, values: dict[str, float | str]) -> None:
    assert not _one(text, values).ok


def test_comma_numbers() -> None:
    assert _one("Ceiling 1,000 ft.", {"ceiling_ft": 1000}).ok
    assert _one("Ceiling 12,500.5 ft.", {"ceiling_ft": 12500.5}).ok
    assert not _one("Ceiling 1,500 ft.", {"ceiling_ft": 1000}).ok


def test_negative_numbers() -> None:
    assert _one("Temperature -5 deg.", {"temp_deg": -5}).ok
    assert not _one("Temperature 5 deg.", {"temp_deg": -5}).ok
    assert not _one("Temperature -5 deg.", {"temp_deg": 5}).ok
    # A range hyphen is not a minus sign.
    assert _one("Visibility 3-5 mi.", {"low_mi": 3, "high_mi": 5}).ok


@pytest.mark.parametrize(
    "text",
    [
        "Observed at 18:15Z.",
        "Observed at 18:15 UTC.",
        "Observed at 1815Z.",
        "Observed at 181815Z.",
        "Observed at 6:15 p.m.",
        "Observed at 6:15pm.",
        "Observed at 18:15.",
    ],
)
def test_time_formats_pass(text: str) -> None:
    r = _one(text, {"observed_at_z": "18:15Z"})
    assert r.ok, r.reasons


def test_time_formats_fail() -> None:
    assert_fails(_one("Observed at 18:16Z.", {"observed_at_z": "18:15Z"}), "time '18:16Z'")
    assert_fails(_one("Observed at 6 p.m.", {"observed_at_z": "18:15Z"}), "time '6 p.m.'")
    assert_fails(_one("Observed at 25:61Z.", {"observed_at_z": "18:15Z"}), "impossible time")
    assert _one("Observed at 12 a.m.", {"t_z": "00:00Z"}).ok
    assert _one("Observed at 12:05 p.m.", {"t_z": "12:05Z"}).ok


def test_identifiers_are_not_numbers() -> None:
    text = (
        f"On I-4, SIM-102 ({FLIGHT}) on route TPA-STX and LAL-TPA rule VIS_LT_3 cites KLAL "
        "per FDOT plan p.26, visibility 2 mi."
    )
    r = check(with_sentence(text, FLIGHT, RULE_VIS, METAR_KLAL))
    assert r.ok, r.reasons


def test_identifier_values_of_cited_facts_are_not_numbers() -> None:
    # "ZJX-101" is the hazard id in the cited CWA fact; without it, 101 is a number.
    assert check(with_sentence("CWA ZJX-101 is active until 20:00Z.", CWA)).ok
    assert_fails(check(with_sentence("CWA ZJX-101 is active.", RULE_TS)), "number '101'")


def test_named_ident_must_be_in_cited_fact() -> None:
    assert_fails(
        check(with_sentence("KMCO visibility is 2 mi.", METAR_KLAL)),
        "names KMCO but no cited fact mentions it",
    )
    assert_fails(
        check(with_sentence("MCO-MLB visibility is 2 mi.", METAR_KLAL)),
        "names MCO-MLB",
    )
    # Reversed direction of a cited segment id is fine.
    assert check(with_sentence("TPA-LAL is red at 18:30Z.", SEG_LT)).ok


def test_non_ascii_numerals_fail() -> None:
    assert_fails(_one("Visibility 1\u00bd mi.", {"visibility_mi": 1.5}), "non-ASCII numeral")
    assert_fails(_one("Visibility \uff12 mi.", {"visibility_mi": 2}), "non-ASCII numeral")


def test_extract_quantities_units() -> None:
    nums, times, bad = C.extract_quantities("2 mi, 800 ft, 72%, 15 kt, 270°, 4 min, 30 s, 150 mph")
    assert [n.unit for n in nums] == ["mi", "ft", "pct", "kt", "deg", "min", "s", "mph"]
    assert times == [] and bad == []


@given(
    n=st.one_of(
        st.integers(min_value=-100_000, max_value=100_000).map(float),
        st.decimals(min_value=-5000, max_value=5000, places=2, allow_nan=False).map(float),
    ),
    fmt=st.sampled_from(["plain", "comma", "decimal"]),
    unit=st.sampled_from(["", " mi", " ft", "%", " miles", " feet", " min"]),
)
def test_random_unmatched_numbers_are_rejected(n: float, fmt: str, unit: str) -> None:
    """Property: any number not matching a cited value makes the sentence fail."""
    cited_values = [2.0, 800.0]  # METAR KLAL: visibility 2 mi, ceiling 800 ft
    assume(all(abs(n - c) > 0.06 * abs(c) + 1e-9 for c in cited_values))
    if fmt == "plain" and n.is_integer():
        num = str(int(n))
    elif fmt == "comma" and n.is_integer():
        num = f"{int(n):,}"
    else:
        num = f"{n:.2f}"
    text = f"KLAL visibility is 2 mi at 18:15Z, and {num}{unit} elsewhere."
    r = check(with_sentence(text, METAR_KLAL))
    assert not r.ok
    assert any("number" in reason for reason in r.reasons), r.reasons


# ---------------------------------------------------------------- wording vs. color
@pytest.mark.parametrize(
    "phrase",
    [
        "It is safe to fly",
        "The flight is clear to go",
        "Go ahead with the flight",
        "Conditions look good to go",
        "There are no concerns",
        "Dispatch may approve it",
        "All clear on the route",
        "VFR conditions are fine",
    ],
)
def test_reassuring_wording_on_red(phrase: str) -> None:
    r = check(with_sentence(f"{phrase} at KLAL with 2 mi visibility.", METAR_KLAL))
    assert not r.ok
    assert any("contradicts code-decided red" in x for x in r.reasons), r.reasons


@pytest.mark.parametrize("phrase", ["safe", "clear to go", "no concerns", "all clear"])
def test_reassuring_wording_on_yellow(phrase: str) -> None:
    assert_fails(_one(f"The route looks {phrase}.", {}), "contradicts code-decided yellow")


def test_unsafe_on_green() -> None:
    assert_fails(_one("The route is unsafe.", {}, color="green"), "contradicts code-decided green")
    assert_fails(_one("It is a no-go.", {}, color="green"), "contradicts code-decided green")
    assert _one("The route is unsafe.", {}, color="red").ok


def test_safe_on_red_even_for_a_green_segment() -> None:
    assert_fails(
        check(with_sentence("LAL-STX is green and safe at 18:30Z.", SEG_LS)),
        "'safe' contradicts code-decided red",
    )


def test_color_contradiction() -> None:
    assert_fails(
        check(with_sentence("LAL-TPA is green at 18:30Z.", SEG_LT)),
        "says 'green' but code-decided color is red",
    )
    assert_fails(
        check(with_sentence("SIM-102 is yellow.", FLIGHT)),
        "says 'yellow' but code-decided color is red",
    )
    # Two segments before one color word: both must have that color.
    assert_fails(
        check(with_sentence("LAL-STX and LAL-TPA are red at 18:30Z.", SEG_LS, SEG_LT)),
        "code-decided color is green",
    )
    # Correct mixed statement passes.
    ok = check(
        with_sentence(
            "The flight is red: LAL-TPA is red while LAL-STX is green at 18:30Z.",
            FLIGHT,
            SEG_LT,
            SEG_LS,
        )
    )
    assert ok.ok, ok.reasons
    # Color word before the segment it describes.
    assert check(with_sentence("Green for LAL-STX at 18:30Z.", SEG_LS)).ok


def test_amber_means_yellow() -> None:
    assert_fails(check(with_sentence("LAL-TPA is amber.", SEG_LT)), "says 'amber'")


@pytest.mark.parametrize(
    "text",
    [
        "You should hold this flight.",
        "I recommend approving the flight.",
        "The flight should be approved.",
        "We must not depart.",
        "Hold the flight until it clears.",
        "This is a go.",
    ],
)
@pytest.mark.parametrize("color", ["green", "yellow", "red"])
def test_decision_language_always_forbidden(text: str, color: Color) -> None:
    assert_fails(_one(text, {}, color=color), "decision language")


# ---------------------------------------------------------------- missing data
NODATA_FACTS = F.facts_for_segments(fx.cycle(), ["ISM-STX"])
ND_SEG = F.segment_status_id("ISM-STX", T0)
ND_RULE = fact_ids.rule("ISM-STX", "NO_DATA", T0)
ND_KISM = fact_ids.freshness("KISM", T0)
ND_KGIF = fact_ids.freshness("KGIF", T0)
ND_PRED = fact_ids.rule("ISM-STX", "NO_PREDICTION", T0)


def nd_check(sentences: list[dict[str, object]]) -> C.CheckResult:
    return C.check_briefing(sentences, NODATA_FACTS, "red", {"ISM-STX": "red"})


ND_VALID = [
    s("ISM-STX is red at 18:30Z because its weather data is missing.", ND_SEG, ND_RULE),
    s("KGIF has no usable METAR: data missing.", ND_KGIF),
    s("KISM's METAR is 120 min old, past the 90 min limit, so it is stale.", ND_KISM),
    s("No prediction is available for ISM-STX.", ND_PRED),
]


def test_missing_data_mentioned_passes() -> None:
    r = nd_check(ND_VALID)
    assert r.ok, r.reasons


def test_missing_data_not_mentioned() -> None:
    quiet = [
        s("ISM-STX is red at 18:30Z.", ND_SEG),
        s("ISM-STX is red.", ND_SEG),
        s("ISM-STX borrows stations.", ND_SEG),
        s("No prediction for ISM-STX.", ND_PRED),
    ]
    assert_fails(nd_check(quiet), "data is missing or stale but no sentence says so")


def test_no_data_flag_forces_requirement() -> None:
    r = check(VALID, no_data=True)
    assert_fails(r, "no sentence says so")


def test_weather_claim_on_no_data_segment() -> None:
    bad = list(ND_VALID)
    bad[3] = s("ISM-STX has thunderstorms.", ND_SEG)
    assert_fails(nd_check(bad), "weather claim about ISM-STX, which has NO_DATA")
    ok = list(ND_VALID)
    ok[3] = s("ISM-STX visibility is unknown because data is missing.", ND_SEG)
    assert nd_check(ok).ok


def test_datetime_fixture_is_utc() -> None:
    assert isinstance(T0, datetime) and T0.utcoffset() is not None
