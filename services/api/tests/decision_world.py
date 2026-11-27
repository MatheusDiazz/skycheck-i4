"""A small synthetic CycleResult with chosen colors, for decision / alert tests (no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from skycheck.contracts import (
    Briefing,
    BriefingSentence,
    Color,
    CycleResult,
    Fact,
    FeedStatus,
    Flight,
    FlightDetail,
    FlightSegmentTiming,
    RuleHit,
    SegmentInfo,
    SegmentStatus,
    StationObs,
    worst,
)
from skycheck.cycle import attach_flight_facts
from skycheck.llm.facts import facts_for_flight

NOW = datetime(2026, 6, 18, 17, 30, tzinfo=UTC)
SEGMENTS = {"LAL-TPA": ["KLAL", "KTPA"], "LAL-STX": ["KLAL", "KGIF"]}
FEEDS = ("metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace")

HITS: dict[Color, RuleHit | None] = {
    "green": None,
    "yellow": RuleHit(
        rule_id="VIS_3_5",
        color="yellow",
        message="visibility 4 mi, minimum 5 mi",
        observed=4,
        threshold=5,
        threshold_source="TEAM DEMO SETTING",
        fact_ids=["F-TEST-VIS"],
    ),
    "red": RuleHit(
        rule_id="VIS_LT_3",
        color="red",
        message="visibility 2 mi, minimum 3 mi",
        observed=2,
        threshold=3,
        threshold_source="FAA VFR/MVFR - CONFIRM",
        fact_ids=["F-TEST-VIS"],
    ),
}


def mk_status(segment_id: str, color: Color, at: datetime = NOW) -> SegmentStatus:
    hit = HITS[color]
    return SegmentStatus(
        segment_id=segment_id,
        valid_at=at,
        color=color,
        weather_color=color,
        traffic_color="green",
        hits=[hit] if hit else [],
        p_below_limits=0.05,
        stations=SEGMENTS[segment_id],
    )


def mk_flight(
    colors: dict[str, Color],
    *,
    flight_id: str = "SIM-1",
    departs_in_min: int = 30,
    now: datetime = NOW,
) -> FlightDetail:
    dep = now + timedelta(minutes=departs_in_min)
    timings = [
        FlightSegmentTiming(
            segment_id=seg,
            enter_at=dep + timedelta(minutes=10 * i),
            exit_at=dep + timedelta(minutes=10 * i + 10),
        )
        for i, seg in enumerate(colors)
    ]
    sts = [mk_status(t.segment_id, colors[t.segment_id], t.enter_at) for t in timings]
    state: Any = "scheduled" if dep > now else "airborne"
    flight = Flight(
        id=flight_id,
        route_id="LAL-TPA",
        origin="TPA",
        destination="LAL",
        departure_at=dep,
        cruise_mph=150,
        cruise_alt_ft=2000,
        timings=timings,
        status=worst(*(s.color for s in sts)),
        state=state,
    )
    return FlightDetail(flight=flight, statuses_at_eta=sts)


def mk_result(
    colors: dict[str, Color] | None = None,
    *,
    at: datetime = NOW,
    flights: list[FlightDetail] | None = None,
    stale_feeds: tuple[str, ...] = (),
) -> CycleResult:
    colors = colors or {"LAL-TPA": "green", "LAL-STX": "green"}
    flights = flights if flights is not None else [mk_flight(colors, now=at)]
    statuses = [mk_status(s, colors.get(s, "green"), at) for s in SEGMENTS]
    stations = [
        StationObs(
            icao=i,
            missing=False,
            observed_at=at - timedelta(minutes=10),
            age_s=600,
            visibility_mi=10,
            ceiling_ft=None,
            sky_reported=True,
        )
        for i in ("KLAL", "KTPA", "KGIF")
    ]
    result = CycleResult(
        cycle_id=f"{at:%Y%m%dT%H%M%S}Z",
        generated_at=at,
        valid_at=at,
        written_at=at,
        source="replay",
        replay_date="2026-06-18",
        feeds=[
            FeedStatus(
                feed=f,  # type: ignore[arg-type]
                ok=f not in stale_feeds,
                last_success_at=at,
                age_s=0,
                stale=f in stale_feeds,
            )
            for f in FEEDS
        ],
        stations=stations,
        segments=[SegmentInfo(segment_id=s, stations=st) for s, st in SEGMENTS.items()],
        statuses=statuses,
        facts=[],
        flights=flights,
    )
    # Facts the hits cite must exist: the real cycle guarantees it; here we add rule facts.
    facts = [
        Fact(
            id="F-TEST-VIS",
            kind="metar",
            text="KLAL visibility 4 mi",
            values={"visibility_mi": 4},
            source="METAR KLAL",
            observed_at=at,
            sim=False,
        )
    ]
    for d in flights:
        facts += facts_for_flight(result, d.flight, d.statuses_at_eta)
    uniq = list({f.id: f for f in facts}.values())
    return result.model_copy(update={"facts": uniq, "flights": attach_flight_facts(flights, uniq)})


def fake_writer(
    detail: Any,
    facts: Any,
    color: Any,
    segment_colors: Any,
    *,
    provider: Any,
    cache: Any,
    now: datetime,
    flight_id: str,
) -> Briefing:
    return Briefing(
        flight_id=flight_id,
        generated_at=now,
        sentences=[BriefingSentence(text=f"Flight is {color}.", fact_ids=[facts[0].id])],
        facts=list(facts),
        fallback=False,
        model="fake",
    )
