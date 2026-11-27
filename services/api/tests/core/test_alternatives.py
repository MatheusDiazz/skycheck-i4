"""core/alternatives.py: proposals only, green only, never before now + lead (M9)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from skycheck.contracts import Color, Flight, FlightSegmentTiming
from skycheck.core import alternatives as alt
from skycheck.core import fact_ids
from skycheck.core import thresholds as th

T0 = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
NOW = T0 - timedelta(hours=2)


def flight(
    *,
    route: str = "ORL-TPA",
    origin: str = "ORL",
    dest: str = "TPA",
    dep: datetime = T0,
    state: str = "held",
    segs: tuple[str, ...] = ("ISM-MCO", "ISM-STX", "LAL-STX", "LAL-TPA"),
) -> Flight:
    return Flight(
        id="SIM-102",
        route_id=route,
        origin=origin,
        destination=dest,
        departure_at=dep,
        cruise_mph=150,
        cruise_alt_ft=1500,
        timings=[FlightSegmentTiming(segment_id=s, enter_at=dep, exit_at=dep) for s in segs],
        status="red",
        state=state,  # type: ignore[arg-type]
    )


def spc(dest: str = "SPC", **kw: object) -> Flight:
    return flight(route="ORL-SPC", dest=dest, segs=("MCO-MLB",), **kw)  # type: ignore[arg-type]


def evaluator(green: Callable[[int, str], bool], base: Flight) -> alt.Evaluate:
    """Fake cycle: green when green(shift_min, destination); timings re-derived per candidate."""

    def run(f: Flight) -> Flight:
        shift = int((f.departure_at - base.departure_at).total_seconds() // 60)
        seg = "MCO-TIX" if f.destination == "TIX" else base.timings[0].segment_id
        segs = [seg] if f.route_id == "ORL-SPC" else [t.segment_id for t in base.timings]
        color: Color = "green" if green(shift, f.destination) else "red"
        timings = [
            FlightSegmentTiming(
                segment_id=s,
                enter_at=f.departure_at + timedelta(minutes=10 * i),
                exit_at=f.departure_at + timedelta(minutes=10 * (i + 1)),
            )
            for i, s in enumerate(segs)
        ]
        return f.model_copy(update={"status": color, "timings": timings})

    return run


def test_thresholds_have_sources() -> None:
    assert th.ALT_SHIFTS_MIN == (15, 30, 45, 60)
    assert th.ALT_SHIFT_MAX.source == "SkyCheck spec"
    assert th.ALT_MIN_LEAD.source == "TEAM DEMO SETTING"


def test_only_green_at_plus_30() -> None:
    f = flight()
    res = alt.suggest(f, NOW, evaluator(lambda s, d: s == 30, f))
    assert [(o.shift_min, o.destination) for o in res.options] == [(30, "TPA")]
    o = res.options[0]
    assert o.status == "green" and o.departure_at == T0 + timedelta(minutes=30)
    assert o.summary == "depart 18:30Z (+30 min) to TPA: every segment green"
    assert o.fact_ids == [
        fact_ids.alternative("SIM-102", o.departure_at, o.destination, t.segment_id)
        for t in o.timings
    ]
    assert {f.id for f in res.facts} == set(o.fact_ids)  # every cited id resolves
    assert o.timings[0].enter_at == o.departure_at  # timings come from the evaluator
    assert res.note is None and res.searched == 8 and res.flight_id == "SIM-102"


def test_tie_later_before_earlier_and_max_two() -> None:
    f = flight()
    res = alt.suggest(f, NOW, evaluator(lambda s, d: True, f))
    assert [o.shift_min for o in res.options] == [15, -15]
    assert res.searched == 2  # stops once it has enough


def test_max_options_one_and_cap() -> None:
    f = flight()
    ok = evaluator(lambda s, d: True, f)
    assert len(alt.suggest(f, NOW, ok, max_options=1).options) == 1
    assert len(alt.suggest(f, NOW, ok, max_options=9).options) == 2


def test_candidate_order_same_destination_first() -> None:
    c = alt.candidates(spc(), NOW)
    assert c[:5] == [
        (0, "TIX", "ORL-SPC"),
        (15, "SPC", "ORL-SPC"),
        (15, "TIX", "ORL-SPC"),
        (-15, "SPC", "ORL-SPC"),
        (-15, "TIX", "ORL-SPC"),
    ]
    assert len(c) == 17  # 8 shifts x 2 destinations + the alternate at shift 0


def test_alternate_destination_at_shift_zero() -> None:
    f = spc()
    res = alt.suggest(f, NOW, evaluator(lambda s, d: d == "TIX", f))
    assert [(o.shift_min, o.destination) for o in res.options] == [(0, "TIX"), (15, "TIX")]
    assert res.options[0].timings[0].segment_id == "MCO-TIX"
    assert res.options[0].summary == "depart 18:00Z (on time) to TIX: every segment green"


@pytest.mark.parametrize(("dest", "expected"), [("SPC", "TIX"), ("MLB", "TIX"), ("TIX", "MLB")])
def test_alternate_pairs(dest: str, expected: str) -> None:
    assert (0, expected, "ORL-SPC") in alt.candidates(spc(dest), NOW)


def test_no_alternate_on_other_routes_or_reverse() -> None:
    assert {d for _, d, _ in alt.candidates(flight(), NOW)} == {"TPA"}
    rev = flight(route="ORL-SPC", origin="SPC", dest="ORL", segs=("MCO-MLB",))
    assert {d for _, d, _ in alt.candidates(rev, NOW)} == {"ORL"}


def test_never_before_now_plus_lead() -> None:
    now = T0 - timedelta(minutes=20)  # earliest allowed = T0 - 10 min
    shifts = [s for s, _, _ in alt.candidates(flight(), now)]
    assert shifts == [15, 30, 45, 60]
    f = flight()
    res = alt.suggest(f, now, evaluator(lambda s, d: True, f))
    lead = timedelta(minutes=th.ALT_MIN_LEAD.value)
    assert all(o.departure_at >= now + lead for o in res.options)


def test_none_pass_note() -> None:
    f = flight()
    res = alt.suggest(f, NOW, evaluator(lambda s, d: False, f))
    assert res.options == [] and res.searched == 8
    assert res.note == "no option within ±60 min passes every check — hold or decide manually"


def test_departed_flights_get_no_options() -> None:
    for state in ("airborne", "landed"):
        f = flight(state=state)
        res = alt.suggest(f, NOW, evaluator(lambda s, d: True, f))
        assert res.options == [] and res.note == "flight already departed" and res.searched == 0


def test_evaluator_raising_is_red() -> None:
    f = flight()
    good = evaluator(lambda s, d: True, f)

    def flaky(c: Flight) -> Flight:
        if c.departure_at == T0 + timedelta(minutes=15):
            raise RuntimeError("boom")
        return good(c)

    res = alt.suggest(f, NOW, flaky)
    assert [o.shift_min for o in res.options] == [-15, 30]

    def always(c: Flight) -> Flight:
        raise ValueError("down")

    assert alt.suggest(f, NOW, always).options == []


def test_evaluator_answering_another_flight_is_rejected() -> None:
    f = flight()
    good = evaluator(lambda s, d: True, f)

    def wrong_time(c: Flight) -> Flight:
        return good(c).model_copy(update={"departure_at": T0})

    def no_timings(c: Flight) -> Flight:
        return good(c).model_copy(update={"timings": []})

    def not_a_flight(c: Flight) -> Flight:
        return "green"  # type: ignore[return-value]

    for bad in (wrong_time, no_timings, not_a_flight):
        assert alt.suggest(f, NOW, bad).options == []


def test_suggest_changes_nothing() -> None:
    f = flight()
    before = f.model_dump()
    alt.suggest(f, NOW, evaluator(lambda s, d: True, f))
    assert f.model_dump() == before and f.state == "held"


COLORS: list[Color] = ["green", "yellow", "red"]


@settings(max_examples=150, deadline=None)
@given(
    table=st.dictionaries(
        st.tuples(st.sampled_from([-60, -45, -30, -15, 0, 15, 30, 45, 60]), st.booleans()),
        st.sampled_from(COLORS),
    ),
    lead_min=st.integers(min_value=-120, max_value=120),
    is_spc=st.booleans(),
    max_options=st.integers(min_value=0, max_value=5),
)
def test_property_only_green_at_most_two(
    table: dict[tuple[int, bool], Color], lead_min: int, is_spc: bool, max_options: int
) -> None:
    f = spc() if is_spc else flight()
    now = T0 - timedelta(minutes=lead_min)
    seen: dict[tuple[int, str], Color] = {}

    def ev(c: Flight) -> Flight:
        shift = int((c.departure_at - f.departure_at).total_seconds() // 60)
        color = table.get((shift, c.destination != f.destination), "red")
        seen[(shift, c.destination)] = color
        return evaluator(lambda s, d: True, f)(c).model_copy(update={"status": color})

    res = alt.suggest(f, now, ev, max_options=max_options)
    assert len(res.options) <= min(2, max_options)
    earliest = now + timedelta(minutes=th.ALT_MIN_LEAD.value)
    for o in res.options:
        assert o.status == "green" and seen[(o.shift_min, o.destination)] == "green"
        assert o.departure_at >= earliest
        assert abs(o.shift_min) <= th.ALT_SHIFT_MAX.value
    assert res.searched == len(seen)
