"""Safety-review fixes in llm/facts.py: distinct rule-fact ids, core freshness, message values."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from skycheck.contracts import CycleResult, RuleHit, SegmentInfo, SegmentStatus, StationObs
from skycheck.core import fact_ids, rules
from skycheck.ingest.facts_basic import build_facts
from skycheck.llm import facts as F
from skycheck.llm.checker import check_briefing

T = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
SEG_ID = "F-SEG-LAL-STX-202606181830"


def _ob(icao: str, vis: float, age_min: float = 10, wx: tuple[str, ...] = ()) -> StationObs:
    return StationObs(
        icao=icao,
        missing=False,
        observed_at=T - timedelta(minutes=age_min),
        visibility_mi=vis,
        ceiling_ft=None,
        sky_reported=True,
        present_weather=list(wx),
    )


def _lakeland() -> tuple[CycleResult, SegmentStatus]:
    obs = {
        "KLAL": _ob("KLAL", 2.0),
        "KGIF": _ob("KGIF", 1.0),
        "KBOW": StationObs(icao="KBOW", missing=True),
    }
    coords = {"KLAL": (28.0, -81.95), "KGIF": (28.06, -81.75), "KBOW": (27.94, -81.78)}
    line = [(-81.95, 28.0), (-81.7, 28.1)]
    st = rules.evaluate_segment(
        rules.SegmentInputs(
            "LAL-STX", T, ["KLAL", "KGIF", "KBOW"], True, obs, coords, line, p_below_limits=None
        )
    )
    facts, _raw = build_facts(T, list(obs.values()), [], [st], {}, {})
    info = SegmentInfo(
        segment_id="LAL-STX", stations=["KLAL", "KGIF", "KBOW"], borrowed_station=True
    )
    cr = CycleResult(
        cycle_id="x",
        generated_at=T,
        valid_at=T,
        written_at=T,
        source="replay",
        feeds=[],
        stations=list(obs.values()),
        segments=[info],
        statuses=[st],
        facts=facts,
    )
    return cr, st


def test_every_hit_has_its_own_rule_fact() -> None:
    cr, st = _lakeland()
    assert [h.rule_id for h in st.hits].count("VIS_LT_3") == 2
    ids = F.rule_fact_ids(st)
    assert len(ids) == len(set(ids)) == len(st.hits)
    got = {f.id for f in F.facts_for_segments(cr, ["LAL-STX"])}
    assert set(ids) <= got
    assert fact_ids.rule("LAL-STX", "VIS_LT_3", T, "KLAL") in got
    assert fact_ids.rule("LAL-STX", "VIS_LT_3", T, "KGIF") in got


def test_same_subject_twice_still_distinct() -> None:
    hit = RuleHit(
        rule_id="TS_WITHIN_20",
        color="red",
        message="thunderstorm area",
        threshold_source="x",
        fact_ids=["F-CWA-ZJX-101"],
    )
    st = SegmentStatus(
        segment_id="LAL-TPA",
        valid_at=T,
        color="red",
        weather_color="red",
        traffic_color="green",
        hits=[hit, hit, hit.model_copy(update={"fact_ids": []})],
        p_below_limits=0.9,
        stations=["KLAL"],
    )
    ids = F.rule_fact_ids(st)
    assert len(set(ids)) == 3


def test_cycle_freshness_fact_without_status_gets_one() -> None:
    cr, _ = _lakeland()
    by = {f.id: f for f in F.facts_for_segments(cr, ["LAL-STX"])}
    kbow = by[fact_ids.freshness("KBOW", T)]
    assert kbow.values["status"] == "missing"
    assert kbow.values["station"] == "KBOW"
    assert F.is_no_data_fact(kbow)


def test_90_4_min_is_stale_by_core() -> None:
    assert F.station_freshness_status(_ob("KLAL", 10, age_min=90.4), T) == "stale"
    assert F.station_freshness_status(_ob("KLAL", 10, age_min=90), T) == "fresh"


def test_no_metar_values_for_station_core_calls_no_data() -> None:
    cr, st = _lakeland()
    # Core says KLAL is NO_DATA (e.g. the metar feed failed) although its obs looks fresh.
    st2 = st.model_copy(update={"missing_stations": ["KBOW", "KLAL"]})
    cr2 = cr.model_copy(update={"statuses": [st2], "facts": []})
    facts = F.facts_for_segments(cr2, ["LAL-STX"])
    by = {f.id: f for f in facts}
    assert by[fact_ids.freshness("KLAL", T)].values["status"] == "missing"
    assert not any(f.kind == "metar" and f.values.get("station") == "KLAL" for f in facts)


def test_rule_fact_values_hold_the_message_numbers() -> None:
    hit = RuleHit(
        rule_id="TS_WITHIN_20",
        color="red",
        message=(
            "thunderstorm at KBOW (TS), 22 mi from the segment; the storm can be up to 5 mi "
            "from the station, so it may be within 20 mi (counted up to 25 mi)"
        ),
        observed=22.3,
        threshold=25,
        threshold_source="x",
        fact_ids=["F-METAR-KBOW-202606181820"],
    )
    st = SegmentStatus(
        segment_id="LAL-TPA",
        valid_at=T,
        color="red",
        weather_color="red",
        traffic_color="green",
        hits=[hit],
        p_below_limits=0.9,
        stations=["KLAL"],
    )
    f = F._rule_fact(st, hit)
    nums = sorted(v for v in f.values.values() if isinstance(v, int | float))
    assert nums == [5, 20, 22, 22.3, 25]
    seg = F._segment_fact(st)
    sents = [{"text": "LAL-TPA is red.", "fact_ids": [seg.id]}] * 3 + [
        {"text": "A storm at KBOW is 22 mi from LAL-TPA, counted up to 25 mi.", "fact_ids": [f.id]}
    ]
    res = check_briefing(sents, [seg, f], "red", {"LAL-TPA": "red"})
    assert res.ok, res.reasons
