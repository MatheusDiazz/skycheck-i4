"""Unit tests for models/common/metar.py (the screening / feature METAR parser)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from models.common.metar import MetarParseError, parse_metar, parse_visibility_sm

REF = datetime(2025, 7, 14, 19, 0, tzinfo=UTC)


# --- visibility ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected", "lt", "gt"),
    [
        ("10SM", 10.0, False, False),
        ("3SM", 3.0, False, False),
        ("1/2SM", 0.5, False, False),
        ("3/4SM", 0.75, False, False),
        ("1 1/2SM", 1.5, False, False),
        ("2 1/4SM", 2.25, False, False),
        ("M1/4SM", 0.25, True, False),
        ("P6SM", 6.0, False, True),
        ("09SM", 9.0, False, False),
        ("11/2SM", 1.5, False, False),  # run-together typo seen in the archive
        ("1/8SM", 0.125, False, False),
    ],
)
def test_parse_visibility_sm(text: str, expected: float, lt: bool, gt: bool) -> None:
    assert parse_visibility_sm(text) == (pytest.approx(expected), lt, gt)


@pytest.mark.parametrize("text", ["////SM", "MSM"])
def test_visibility_missing(text: str) -> None:
    assert parse_visibility_sm(text) == (None, False, False)


@pytest.mark.parametrize("text", ["ABC", "1 2SM", "1/0SM"])
def test_visibility_garbage_raises(text: str) -> None:
    with pytest.raises(ValueError):
        parse_visibility_sm(text)


def test_mixed_fraction_in_full_report() -> None:
    m = parse_metar("KLAL 141853Z 27015G25KT 1 1/2SM +TSRA BR BKN008 OVC025CB 24/22 A2990", REF)
    assert m.visibility_sm == pytest.approx(1.5)
    assert m.visibility_less_than is False
    assert m.ceiling_ft == 800
    assert m.has_ts and not m.has_vcts
    assert m.weather == ("+TSRA", "BR")
    assert m.wind_dir_deg == 270 and m.wind_speed_kt == 15 and m.wind_gust_kt == 25
    assert m.cb_tcu_in_sky and m.cb_tcu
    assert m.temp_c == 24 and m.dewpoint_c == 22 and m.dewpoint_spread_c == 2
    assert m.altimeter_inhg == pytest.approx(29.90)
    assert m.unparsed == ()


def test_less_than_quarter_mile() -> None:
    m = parse_metar("KMCO 141953Z 00000KT M1/4SM FG VV002 23/23 A3001", REF)
    assert m.visibility_sm == 0.25 and m.visibility_less_than
    assert m.ceiling_ft == 200  # VV counts as a ceiling
    assert m.weather == ("FG",)


def test_whole_number_not_confused_with_mixed_fraction() -> None:
    m = parse_metar("KTPA 141853Z 1SM -RA OVC005 24/23 A2995", REF)
    assert m.visibility_sm == 1.0


# --- ceiling ---------------------------------------------------------------------


def test_ceiling_is_lowest_bkn_or_ovc_not_few_sct() -> None:
    m = parse_metar("KISM 141853Z 18010KT 10SM FEW004 SCT008 BKN015 OVC040 30/24 A3000", REF)
    assert m.ceiling_ft == 1500
    assert [lyr.cover for lyr in m.sky or ()] == ["FEW", "SCT", "BKN", "OVC"]


def test_no_ceiling_when_only_scattered() -> None:
    m = parse_metar("KISM 141853Z 18010KT 10SM FEW030 SCT250 30/24 A3000", REF)
    assert m.ceiling_ft is None and not m.ceiling_unknown


def test_clear_sky_is_not_missing() -> None:
    m = parse_metar("KMLB 141853Z AUTO 09008KT 10SM CLR 31/22 A3002 RMK AO2", REF)
    assert m.sky == () and m.ceiling_ft is None and not m.ceiling_unknown


def test_missing_sky_and_visibility_are_none() -> None:
    m = parse_metar("KBOW 141855Z AUTO 01004KT A2997 RMK AO2 PWINO", REF)
    assert m.visibility_sm is None
    assert m.sky is None and m.ceiling_unknown and m.ceiling_ft is None


def test_vv_unknown_height_is_ceiling_unknown() -> None:
    m = parse_metar("KGIF 141855Z AUTO 00000KT 1/4SM FG VV/// 22/22 A3000", REF)
    assert m.ceiling_ft is None and m.ceiling_unknown


def test_split_sky_group_typo_keeps_low_ceiling() -> None:
    m = parse_metar("KLAL 181850Z 10009G21KT 10SM BKN 005 OVC060 27/23 A3004", REF)
    assert m.ceiling_ft == 500 and m.unparsed == ()


def test_zero_for_o_typo_keeps_low_ceiling() -> None:
    m = parse_metar("KMCO 141853Z 10005KT 2SM BR 0VC002 22/22 A3000", REF)
    assert m.ceiling_ft == 200


# --- thunderstorms ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("wx", "ts", "vcts"),
    [
        ("TS", True, False),
        ("+TSRA", True, False),
        ("-TSRA", True, False),
        ("TSRAGR", True, False),
        ("VCTS", False, True),
        ("-RA", False, False),
        ("VCSH", False, False),
        ("TS-RA", True, False),  # malformed but still a thunderstorm
        ("-RAVCTS", False, True),
    ],
)
def test_thunderstorm_flags(wx: str, ts: bool, vcts: bool) -> None:
    m = parse_metar(f"KLAL 141853Z 27010KT 5SM {wx} BKN030 28/24 A2995", REF)
    assert (m.has_ts, m.has_vcts) == (ts, vcts)


def test_vcts_with_ts_both_flags() -> None:
    m = parse_metar("KTPA 141853Z 27010KT 3SM TSRA VCTS BKN030CB 28/24 A2995", REF)
    assert m.has_ts and m.has_vcts


# --- remarks ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rmk", "cb"),
    [
        ("AO2 TSB32 OCNL LTGICCG OHD TS OHD MOV E CB DSNT W", True),
        ("AO2 CBMAM DSNT SE", True),
        ("AO2 TCU DSNT N", True),
        ("AO2 ACSL DSNT W SLP145", False),
        ("AO2 SLP145 T02940239", False),
    ],
)
def test_cb_tcu_in_remarks(rmk: str, cb: bool) -> None:
    m = parse_metar(f"KMCO 141853Z 27010KT 10SM SCT040 30/22 A2995 RMK {rmk}", REF)
    assert m.cb_tcu_in_remarks is cb
    assert m.cb_tcu is cb  # no CB/TCU in the sky groups here


def test_remarks_do_not_leak_into_body() -> None:
    # "TS OHD" in remarks must not become present weather.
    m = parse_metar("KMCO 141853Z 27010KT 10SM SCT040 30/22 A2995 RMK AO2 TSE10 TS DSNT E", REF)
    assert not m.has_ts and m.weather == ()
    assert m.remarks.startswith("AO2 TSE10")


def test_lightning_remark() -> None:
    m = parse_metar("KMLB 141901Z AUTO 29/24 A3010 RMK AO2 LTG DSNT S AND SW PWINO $", REF)
    assert m.lightning_in_remarks
    assert m.remarks.endswith("PWINO")


# --- header / time ---------------------------------------------------------------


def test_header_and_time_resolution() -> None:
    m = parse_metar("SPECI KTPA 141912Z COR 27010KT 10SM FEW040 30/22 A2995", REF)
    assert m.report_type == "SPECI" and m.station == "KTPA" and m.corrected
    assert m.observed_at == datetime(2025, 7, 14, 19, 12, tzinfo=UTC)


def test_time_resolution_across_month_boundary() -> None:
    ref = datetime(2025, 8, 1, 0, 5, tzinfo=UTC)
    m = parse_metar("KTPA 312353Z 27010KT 10SM FEW040 30/22 A2995", ref)
    assert m.observed_at == datetime(2025, 7, 31, 23, 53, tzinfo=UTC)


def test_no_ref_time_gives_none() -> None:
    assert parse_metar("KTPA 312353Z 27010KT 10SM CLR 30/22 A2995").observed_at is None


def test_variable_and_calm_wind() -> None:
    m = parse_metar("KISM 141853Z VRB04KT 10SM CLR 30/22 A2995", REF)
    assert m.wind_variable and m.wind_dir_deg is None and m.wind_speed_kt == 4
    m = parse_metar("KISM 141853Z 00000KT 10SM CLR M01/M03 A2995", REF)
    assert m.wind_speed_kt == 0 and m.temp_c == -1 and m.dewpoint_c == -3


@pytest.mark.parametrize("raw", ["", "METAR", "MCO 141853Z 10SM", "KTPA 10SM CLR"])
def test_unreadable_header_raises(raw: str) -> None:
    with pytest.raises(MetarParseError):
        parse_metar(raw, REF)


@pytest.mark.parametrize(
    ("raw", "vis"),
    [
        ("KMCO 061253Z 10005KT 7 SM FEW020 26/25 A3001", 7.0),
        ("KLAL 092030Z 16011KT 7SMSM TS BKN011 31/19 A2990", 7.0),
        ("KTPA 141853Z 00000KT <1/4SM FG VV001 22/22 A3000", 0.25),
    ],
)
def test_archive_typos_repaired(raw: str, vis: float) -> None:
    assert parse_metar(raw, REF).visibility_sm == pytest.approx(vis)
