from datetime import UTC, datetime, timedelta, timezone

from skycheck.core import fact_ids


def test_ids_are_stable_and_utc() -> None:
    t = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    est = t.astimezone(timezone(timedelta(hours=-4)))
    assert fact_ids.metar("KLAL", t) == "F-METAR-KLAL-202606181830" == fact_ids.metar("KLAL", est)
    assert fact_ids.freshness("klal", t) == "F-FRESH-KLAL-202606181830"
    assert fact_ids.hazard("cwa", "ZJX-101") == "F-CWA-ZJX-101"
    assert fact_ids.rule("LAL-TPA", "VIS_LT_3", t).startswith("F-RULE-LAL-TPA-VIS_LT_3-")
    assert fact_ids.taf("KTPA", t).startswith("F-TAF-")
    assert fact_ids.pirep("p1") == "F-PIREP-p1"
    assert fact_ids.prediction("LAL-TPA", t).startswith("F-PRED-")
    assert fact_ids.timing("SIM-101", "LAL-TPA") == "F-TIME-SIM-101-LAL-TPA"
    assert fact_ids.traffic("abc123", t).startswith("F-TRAFFIC-abc123-")


def test_rule_subject_separates_same_rule_hits() -> None:
    t = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    a = fact_ids.rule("LAL-STX", "VIS_LT_3", t, "klal")
    b = fact_ids.rule("LAL-STX", "VIS_LT_3", t, "KGIF")
    assert a == "F-RULE-LAL-STX-VIS_LT_3-KLAL-202606181830"
    assert a != b != fact_ids.rule("LAL-STX", "VIS_LT_3", t)
