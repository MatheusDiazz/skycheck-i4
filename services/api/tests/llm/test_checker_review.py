"""Checker fixes from the safety review: exact decimals, word quantities, one sentence per
item, per-station NO_DATA, numbers owned by the named station, more forbidden wording."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from skycheck.contracts import Color, Fact
from skycheck.llm import checker as C

T = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)


def _f(fid: str, values: dict[str, float | str], text: str = "", kind: str = "metar") -> Fact:
    return Fact(
        id=fid,
        kind=kind,  # type: ignore[arg-type]
        text=text or fid,
        values=values,
        source="test",
        observed_at=T,
        sim=False,
    )


KLAL = _f("F-METAR-KLAL-202606181815", {"station": "KLAL", "visibility_mi": 2.9, "ceiling_ft": 960})
KGIF = _f("F-METAR-KGIF-202606181815", {"station": "KGIF", "visibility_mi": 1})
SEG = _f(
    "F-SEG-LAL-TPA-202606181830",
    {"segment_id": "LAL-TPA", "color": "red", "valid_at_z": "18:30Z"},
    kind="rule",
)
KBOW = _f(
    "F-FRESH-KBOW-202606181830",
    {"station": "KBOW", "status": "missing"},
    text="KBOW: no usable METAR (data missing)",
    kind="freshness",
)
FACTS = [KLAL, KGIF, SEG]


def _check(
    text: str, ids: list[str], facts: list[Fact] = FACTS, color: Color = "red"
) -> C.CheckResult:
    base = [{"text": "LAL-TPA is red at 18:30Z.", "fact_ids": [SEG.id]}] * 3
    return C.check_briefing(
        [*base, {"text": text, "fact_ids": ids}], facts, color, {"LAL-TPA": color}
    )


@pytest.mark.parametrize(
    "text",
    [
        "KLAL visibility 3.0 mi.",  # 2.9 rounded up across the 3 mi minimum
        "KLAL visibility 3 mi.",
        "KLAL visibility 2.8 mi.",
        "KLAL ceiling 1,000.5 ft.",  # 960 across the 1000 ft minimum
        "KLAL ceiling 1,000 ft.",
        "KLAL ceiling 960.4 ft.",
    ],
)
def test_decimals_must_be_exact(text: str) -> None:
    assert not _check(text, [KLAL.id]).ok


@pytest.mark.parametrize(
    "text", ["KLAL visibility 2.9 mi.", "KLAL visibility 2.90 mi.", "KLAL ceiling 960 ft."]
)
def test_exact_decimals_pass(text: str) -> None:
    r = _check(text, [KLAL.id])
    assert r.ok, r.reasons


def test_fraction_at_printed_precision() -> None:
    third = _f("F-METAR-KLAL-202606181815", {"station": "KLAL", "visibility_mi": 0.33})
    assert _check("KLAL visibility 1/3 mi.", [third.id], [third, SEG]).ok
    two = _f("F-METAR-KLAL-202606181815", {"station": "KLAL", "visibility_mi": 2})
    assert not _check("KLAL visibility 5/2 mi.", [two.id], [two, SEG]).ok


@pytest.mark.parametrize(
    "text",
    [
        "KLAL visibility is half a mile.",
        "KLAL visibility is several miles.",
        "KLAL visibility is a mile.",
        "KLAL visibility is a quarter mile.",
        "KLAL ceiling is a few hundred feet.",
        "KLAL ceiling is a thousand feet.",
        "KLAL visibility is a couple of miles.",
        "KLAL visibility is measured in miles.",
        "KLAL METAR is minutes old.",
        "The chance is some percent.",
    ],
)
def test_unit_words_without_a_checked_number_fail(text: str) -> None:
    assert not _check(text, [KLAL.id]).ok


def test_unit_after_digit_still_passes() -> None:
    r = _check("KLAL has a ceiling of 960 ft and visibility 2.9 mi.", [KLAL.id])
    assert r.ok, r.reasons


def test_several_sentences_in_one_item_fail() -> None:
    r = _check("KLAL visibility 2.9 mi. Nothing else to add.", [KLAL.id])
    assert any("more than one sentence" in x for x in r.reasons), r.reasons


def test_number_must_come_from_the_named_station() -> None:
    r = _check("KGIF visibility 2.9 mi.", [KLAL.id, KGIF.id])
    assert any("about KGIF" in x for x in r.reasons), r.reasons
    r = _check("KGIF visibility 1 mi and KLAL visibility 2.9 mi.", [KLAL.id, KGIF.id])
    assert r.ok, r.reasons
    r = _check("KGIF visibility 2.9 mi and KLAL visibility 1 mi.", [KLAL.id, KGIF.id])
    assert not r.ok


def test_naming_a_no_data_station_needs_missing_wording() -> None:
    facts = [*FACTS, KBOW]
    base = [{"text": "Data is missing for KBOW.", "fact_ids": [KBOW.id]}] * 3
    bad = C.check_briefing(
        [*base, {"text": "KBOW is in the area.", "fact_ids": [KBOW.id]}], facts, "red", {}
    )
    assert any("KBOW, which has NO_DATA" in x for x in bad.reasons), bad.reasons
    ok = C.check_briefing(
        [*base, {"text": "KBOW data is stale.", "fact_ids": [KBOW.id]}], facts, "red", {}
    )
    assert ok.ok, ok.reasons


@pytest.mark.parametrize(
    "phrase",
    [
        "conditions look VFR",
        "visibility is fine",
        "clear skies",
        "skies are clear",
        "the METAR is current",
        "good conditions",
        "good visibility",
        "it is clear",
        "the corridor looks clear",
        "the route is clear of storms",
    ],
)
@pytest.mark.parametrize("color", ["yellow", "red"])
def test_reassuring_words_fail_on_yellow_and_red(phrase: str, color: Color) -> None:
    r = _check(f"At KLAL {phrase}.", [KLAL.id], color=color)
    assert not r.ok
