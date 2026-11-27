"""A small, hand-built CycleResult used by the facts and checker tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from skycheck.contracts import (
    CycleResult,
    FeedStatus,
    Flight,
    FlightSegmentTiming,
    HazardArea,
    RuleHit,
    SegmentInfo,
    SegmentStatus,
    StationObs,
)
from skycheck.core import fact_ids

T0 = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
KLAL_AT = datetime(2026, 6, 18, 18, 15, tzinfo=UTC)  # 15 min old
KTPA_AT = datetime(2026, 6, 18, 17, 53, tzinfo=UTC)  # 37 min old
KISM_AT = datetime(2026, 6, 18, 16, 30, tzinfo=UTC)  # 120 min old -> stale
KMCO_AT = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)


def stations() -> list[StationObs]:
    return [
        StationObs(
            icao="KLAL",
            missing=False,
            observed_at=KLAL_AT,
            visibility_mi=2,
            ceiling_ft=800,
            sky_reported=True,
            present_weather=["+TSRA"],
            raw_ref="metar:KLAL:1815",
        ),
        StationObs(
            icao="KTPA",
            missing=False,
            observed_at=KTPA_AT,
            visibility_mi=10,
            ceiling_ft=None,
            sky_reported=True,
        ),
        StationObs(
            icao="KISM",
            missing=False,
            observed_at=KISM_AT,
            visibility_mi=6,
            ceiling_ft=4500,
            sky_reported=True,
        ),
        StationObs(icao="KGIF", missing=True),
        StationObs(
            icao="KMCO",
            missing=False,
            observed_at=KMCO_AT,
            visibility_mi=1.5,
            ceiling_ft=2500,
            sky_reported=True,
        ),
    ]


def hits_lal_tpa() -> list[RuleHit]:
    return [
        RuleHit(
            rule_id="VIS_LT_3",
            color="red",
            message="visibility 2 mi, minimum 3 mi",
            observed=2,
            threshold=3,
            threshold_source="FDOT plan p.26",
            fact_ids=[fact_ids.metar("KLAL", KLAL_AT)],
        ),
        RuleHit(
            rule_id="P_BELOW_GT_60",
            color="red",
            message="probability below limits 72%, limit 60%",
            observed=0.72,
            threshold=0.6,
            threshold_source="TEAM DEMO SETTING",
            fact_ids=[fact_ids.prediction("LAL-TPA", T0)],
        ),
        RuleHit(
            rule_id="TS_WITHIN_20",
            color="red",
            message="thunderstorm area 12 mi from the segment",
            observed=12,
            threshold=20,
            threshold_source="SkyCheck spec",
            fact_ids=[fact_ids.hazard("cwa", "ZJX-101")],
        ),
    ]


def statuses(valid_at: datetime = T0) -> list[SegmentStatus]:
    return [
        SegmentStatus(
            segment_id="LAL-TPA",
            valid_at=valid_at,
            color="red",
            weather_color="red",
            traffic_color="green",
            hits=hits_lal_tpa(),
            p_below_limits=0.72,
            stations=["KLAL", "KTPA"],
        ),
        SegmentStatus(
            segment_id="ISM-STX",
            valid_at=valid_at,
            color="red",
            weather_color="red",
            traffic_color="green",
            hits=[
                RuleHit(
                    rule_id="NO_DATA",
                    color="red",
                    message="KGIF METAR missing; KISM METAR 120 min old",
                    observed="KGIF",
                    threshold=90,
                    threshold_source="SkyCheck spec",
                    fact_ids=[fact_ids.freshness("KGIF", valid_at)],
                ),
                RuleHit(
                    rule_id="NO_PREDICTION",
                    color="yellow",
                    message="no prediction available",
                    threshold_source="SkyCheck spec",
                ),
            ],
            p_below_limits=None,
            stations=["KISM", "KGIF"],
            missing_stations=["KGIF", "KISM"],
            borrowed_station=True,
        ),
        SegmentStatus(
            segment_id="ISM-MCO",
            valid_at=valid_at,
            color="yellow",
            weather_color="yellow",
            traffic_color="green",
            hits=[
                RuleHit(
                    rule_id="CEIL_1000_3000",
                    color="yellow",
                    message="ceiling 2500 ft, green at 3000 ft",
                    observed=2500,
                    threshold=3000,
                    threshold_source="FAA VFR/MVFR - CONFIRM",
                    fact_ids=[fact_ids.metar("KMCO", KMCO_AT)],
                )
            ],
            p_below_limits=0.1,
            stations=["KMCO"],
        ),
        SegmentStatus(
            segment_id="LAL-STX",
            valid_at=valid_at,
            color="green",
            weather_color="green",
            traffic_color="green",
            hits=[],
            p_below_limits=0.05,
            stations=["KTPA"],
        ),
    ]


def cycle(statuses_: list[SegmentStatus] | None = None) -> CycleResult:
    return CycleResult(
        cycle_id="c-1",
        generated_at=T0,
        valid_at=T0,
        written_at=T0,
        source="replay",
        replay_date="2026-06-18",
        feeds=[FeedStatus(feed="metar", ok=True, last_success_at=T0, age_s=0, stale=False)],
        stations=stations(),
        segments=[
            SegmentInfo(segment_id="LAL-TPA", stations=["KLAL", "KTPA"]),
            SegmentInfo(segment_id="ISM-STX", stations=["KISM", "KGIF"], borrowed_station=True),
            SegmentInfo(segment_id="ISM-MCO", stations=["KMCO"]),
            SegmentInfo(segment_id="LAL-STX", stations=["KTPA"]),
            SegmentInfo(segment_id="MCO-MLB", stations=["KMLB"]),
        ],
        statuses=statuses_ if statuses_ is not None else statuses(),
        facts=[],
        hazards=[
            HazardArea(
                id="ZJX-101",
                feed="cwa",
                hazard="ts",
                geometry={"type": "Polygon", "coordinates": []},
                valid_from=datetime(2026, 6, 18, 18, 0, tzinfo=UTC),
                valid_to=datetime(2026, 6, 18, 20, 0, tzinfo=UTC),
            )
        ],
    )


def flight(status: str = "red") -> Flight:
    dep = datetime(2026, 6, 18, 18, 40, tzinfo=UTC)
    return Flight(
        id="SIM-102",
        route_id="TPA-STX",
        origin="TPA",
        destination="STX",
        departure_at=dep,
        cruise_mph=150,
        cruise_alt_ft=1500,
        timings=[
            FlightSegmentTiming(
                segment_id="LAL-TPA",
                enter_at=dep + timedelta(minutes=2),
                exit_at=dep + timedelta(minutes=14),
            ),
            FlightSegmentTiming(
                segment_id="LAL-STX",
                enter_at=dep + timedelta(minutes=14),
                exit_at=dep + timedelta(minutes=21),
            ),
        ],
        status=status,  # type: ignore[arg-type]
        state="scheduled",
    )
