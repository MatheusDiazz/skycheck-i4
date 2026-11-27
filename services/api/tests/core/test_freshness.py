from datetime import datetime, timedelta

import pytest

from skycheck.core import fact_ids
from skycheck.core.freshness import check_station, is_recent, no_data_hits
from skycheck.core.thresholds import METAR_MAX_AGE
from tests.core.conftest import T0, obs


@pytest.mark.parametrize(
    ("o", "ok", "reason"),
    [
        (None, False, "no METAR"),
        (obs(missing=True), False, "no METAR"),
        (obs(age_min=90), True, None),  # exactly the limit is fresh
        (obs(age_min=90.01), False, "METAR 91 min old (limit 90 min)"),
        (obs(age_min=91), False, "METAR 91 min old (limit 90 min)"),
        (obs(age_min=95), False, "METAR 95 min old (limit 90 min)"),
        (obs(age_min=-0.05), True, None),  # 3 s in the future: clock jitter
        (obs(age_min=-1), False, "METAR time is in the future (clock skew)"),
        (obs(vis=None), False, "visibility missing"),
        (obs(vis=float("nan")), False, "visibility invalid"),
        (obs(vis=-1), False, "visibility invalid"),
        (obs(sky=False), False, "sky condition missing"),
        (obs(ceil=-100), False, "ceiling invalid"),
        (obs(ceil=None, sky=True), True, None),  # CLR/SKC is not missing
    ],
)
def test_check_station(o, ok, reason) -> None:  # type: ignore[no-untyped-def]
    chk = check_station(o, T0)
    assert chk.ok is ok
    assert chk.reason == reason


def test_check_station_time_problems() -> None:
    o = obs().model_copy(update={"observed_at": None, "missing": False})
    assert check_station(o, T0).reason == "METAR time missing"
    naive = obs().model_copy(update={"observed_at": datetime(2026, 6, 18, 17, 50)})
    assert check_station(naive, T0).reason == "METAR time unreadable"
    assert not is_recent(None, T0)
    assert not is_recent(obs(age_min=91), T0)
    assert is_recent(obs(vis=None), T0)  # fields not checked


def test_one_stale_station_of_several() -> None:
    m = {"KLAL": obs("KLAL"), "KGIF": obs("KGIF", age_min=95), "KBOW": obs("KBOW")}
    hits, missing = no_data_hits("LAL-STX", ["KLAL", "KGIF", "KBOW"], m, T0)
    assert missing == ["KGIF"]
    assert len(hits) == 1
    h = hits[0]
    assert h.rule_id == "NO_DATA" and h.color == "red"
    assert h.message == "no data from KGIF: METAR 95 min old (limit 90 min)"
    assert h.fact_ids == [fact_ids.freshness("KGIF", T0)]
    assert h.threshold_source == METAR_MAX_AGE.source


def test_absent_station_and_wrong_icao() -> None:
    m = {"KLAL": obs("KTPA")}
    hits, missing = no_data_hits("LAL-TPA", ["KTPA", "KLAL"], m, T0)
    assert missing == ["KLAL", "KTPA"]
    assert [h.message for h in hits] == [
        "no data from KLAL: METAR filed under KTPA",
        "no data from KTPA: no METAR",
    ]


def test_metar_feed_failed_makes_all_missing() -> None:
    m = {"KLAL": obs("KLAL"), "KTPA": obs("KTPA")}
    hits, missing = no_data_hits("LAL-TPA", ["KLAL", "KTPA"], m, T0, ["metar"])
    assert missing == ["KLAL", "KTPA"]
    msgs = [h.message for h in hits]
    assert "feed metar failed" in msgs
    assert "no data from KLAL: metar feed failed" in msgs
    assert all(h.color == "red" for h in hits)


def test_failed_cwa_is_red_without_missing_station() -> None:
    m = {"KLAL": obs("KLAL"), "KTPA": obs("KTPA")}
    hits, missing = no_data_hits("LAL-TPA", ["KLAL", "KTPA"], m, T0, {"cwa"})
    assert missing == []
    assert len(hits) == 1
    assert hits[0].message == "feed cwa failed"
    assert hits[0].fact_ids == [fact_ids.freshness("cwa", T0)]


def test_all_fresh_no_hits() -> None:
    m = {"KLAL": obs("KLAL", age_min=0), "KTPA": obs("KTPA", at=T0 + timedelta(seconds=2))}
    assert no_data_hits("LAL-TPA", ["KLAL", "KTPA"], m, T0) == ([], [])
