"""llm/facts.py: the id-tagged Fact list is the only briefing input."""

from __future__ import annotations

from datetime import timedelta

from skycheck.contracts import Fact, SegmentStatus
from skycheck.core import fact_ids
from skycheck.llm import facts as F
from tests.llm import briefing_fixtures as fx


def _by_id(facts: list[Fact]) -> dict[str, Fact]:
    return {f.id: f for f in facts}


def _at_eta(seg_ids: tuple[str, ...]) -> list[SegmentStatus]:
    return [s for s in fx.statuses() if s.segment_id in seg_ids]


def test_segment_facts_cover_status_hits_evidence_and_stations() -> None:
    facts = F.facts_for_segments(fx.cycle(), ["LAL-TPA"])
    ids = [f.id for f in facts]
    assert len(ids) == len(set(ids)), "deduplicated"
    by = _by_id(facts)
    seg = by[F.segment_status_id("LAL-TPA", fx.T0)]
    assert seg.values["color"] == "red" and "RED" in seg.text
    vis = by[fact_ids.rule("LAL-TPA", "VIS_LT_3", fx.T0)]
    assert vis.kind == "rule" and vis.text.endswith("visibility 2 mi, minimum 3 mi")
    assert vis.values["observed_visibility_mi"] == 2 and vis.values["threshold_visibility_mi"] == 3
    pb = by[fact_ids.rule("LAL-TPA", "P_BELOW_GT_60", fx.T0)]
    assert pb.values["observed_probability_pct"] == 72
    assert pb.values["threshold_probability_pct"] == 60
    assert by[fact_ids.prediction("LAL-TPA", fx.T0)].values["probability_pct"] == 72
    cwa = by[fact_ids.hazard("cwa", "ZJX-101")]
    assert cwa.values["valid_to_z"] == "20:00Z"
    klal = by[fact_ids.freshness("KLAL", fx.T0)]
    assert klal.values["age_min"] == 15 and klal.values["status"] == "fresh"
    metar = by[fact_ids.metar("KLAL", fx.KLAL_AT)]
    assert metar.values == {
        "station": "KLAL",
        "visibility_mi": 2,
        "observed_at_z": "18:15Z",
        "ceiling_ft": 800,
        "present_weather": "+TSRA",
    }
    assert all(not f.sim for f in facts)


def test_facts_are_deterministic_and_ordered() -> None:
    a = F.facts_for_segments(fx.cycle(), ["LAL-TPA", "ISM-MCO", "LAL-TPA"])
    b = F.facts_for_segments(fx.cycle(), ["LAL-TPA", "ISM-MCO"])
    assert a == b
    assert a[0].id == F.segment_status_id("LAL-TPA", fx.T0)


def test_cycle_facts_win_over_synthesized_ones() -> None:
    r = fx.cycle()
    own = Fact(
        id=fact_ids.prediction("LAL-TPA", fx.T0),
        kind="prediction",
        text="cycle's own prediction fact",
        values={"probability_pct": 72},
        source="SkyCheck weather model v3",
        observed_at=fx.T0,
        sim=False,
    )
    r = r.model_copy(update={"facts": [own]})
    assert own in F.facts_for_segments(r, ["LAL-TPA"])


def test_stale_and_missing_stations_get_no_weather_values() -> None:
    facts = F.facts_for_segments(fx.cycle(), ["ISM-STX"])
    by = _by_id(facts)
    kism = by[fact_ids.freshness("KISM", fx.T0)]
    assert kism.values["status"] == "stale" and kism.values["age_min"] == 120
    kgif = by[fact_ids.freshness("KGIF", fx.T0)]
    assert kgif.values["status"] == "missing" and "missing" in kgif.text
    assert not any(f.kind == "metar" for f in facts), "no METAR values from stale data"
    assert F.is_no_data_fact(kism) and F.is_no_data_fact(kgif)
    assert F.is_no_data_fact(by[fact_ids.rule("ISM-STX", "NO_DATA", fx.T0)])
    assert "borrows stations" in by[F.segment_status_id("ISM-STX", fx.T0)].text


def test_incomplete_metar_is_no_data() -> None:
    r = fx.cycle()
    stations = [
        s.model_copy(update={"sky_reported": False}) if s.icao == "KTPA" else s for s in r.stations
    ]
    facts = F.facts_for_segments(r.model_copy(update={"stations": stations}), ["LAL-STX"])
    fresh = _by_id(facts)[fact_ids.freshness("KTPA", fx.T0)]
    assert fresh.values["status"] == "incomplete" and F.is_no_data_fact(fresh)
    assert not any(f.kind == "metar" for f in facts)


def test_absent_segment_is_red_no_data() -> None:
    facts = F.facts_for_segments(fx.cycle(), ["MCO-MLB"])
    by = _by_id(facts)
    assert by[F.segment_status_id("MCO-MLB", fx.T0)].values["color"] == "red"
    assert F.is_no_data_fact(by[fact_ids.rule("MCO-MLB", "NO_DATA", fx.T0)])
    assert by[fact_ids.freshness("KMLB", fx.T0)].values["status"] == "missing"


def test_flight_facts_add_timing_and_status() -> None:
    fl = fx.flight(status="green")
    facts = F.facts_for_flight(fx.cycle(), fl, _at_eta(("LAL-TPA", "LAL-STX")))
    by = _by_id(facts)
    status = by[F.flight_status_id("SIM-102", fx.T0)]
    # Stored status says green but a segment at ETA is red: only ever more cautious.
    assert status.values["color"] == "red" and status.sim
    t = by[fact_ids.timing("SIM-102", "LAL-TPA")]
    assert t.kind == "timing" and t.sim
    assert t.values["enter_at_z"] == "18:42Z" and t.values["exit_at_z"] == "18:54Z"
    assert t.values["minutes_from_departure"] == 2
    assert t.values["exit_minutes_from_departure"] == 14
    assert fact_ids.rule("LAL-TPA", "VIS_LT_3", fx.T0) in by
    assert facts[0].id == status.id


def test_flight_color_missing_eta_status_is_red() -> None:
    fl = fx.flight(status="green")
    green_only = _at_eta(("LAL-STX",))
    assert F.flight_color(fl, green_only) == "red"


def test_flight_uses_eta_statuses() -> None:
    later = fx.T0 + timedelta(minutes=10)
    st = [s for s in fx.statuses(later) if s.segment_id in ("LAL-TPA", "LAL-STX")]
    facts = F.facts_for_flight(fx.cycle(), fx.flight(), st)
    assert F.segment_status_id("LAL-TPA", later) in _by_id(facts)


def test_rule_value_helpers() -> None:
    assert F._rule_value("NO_PREDICTION", 3) == ("value", 3)
    assert F._rule_value("PIREP_MOD_PLUS", "moderate") == ("", "moderate")
    assert F._rule_value("P_BELOW_GT_30", 0.3) == ("probability_pct", 30)
    assert F._num(2.0) == 2 and F._num(1.234) == 1.23


def test_age_from_age_s_when_no_time() -> None:
    obs = fx.stations()[1].model_copy(update={"observed_at": None, "age_s": 600.0})
    assert F._age_min(obs, fx.T0) == 10
    # core.freshness decides: no METAR time is not usable, whatever age_s says.
    assert F.station_freshness_status(obs, fx.T0) == "missing"
    assert F.station_freshness_status(None, fx.T0) == "missing"


def test_fact_list_text() -> None:
    facts = F.facts_for_flight(fx.cycle(), fx.flight(), _at_eta(("LAL-TPA", "LAL-STX")))
    lines = F.fact_list_text(facts)
    assert len(lines) == len(facts)
    assert lines[0].startswith("[F-FLIGHT-SIM-102-") and lines[0].endswith(", SIM)")
    assert all(line.startswith("[F-") for line in lines)
