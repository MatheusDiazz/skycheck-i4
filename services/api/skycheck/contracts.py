"""Shared contracts for SkyCheck I-4 (AGENTS.md §4).

This module is the single source of truth for API types. The front end consumes
generated TypeScript (`pnpm gen:api`). Changing anything here is a `contract:` change:
regenerate the TS types and fix both sides in the same PR.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Color = Literal["green", "yellow", "red"]
FeedName = Literal["metar", "taf", "pirep", "cwa", "gairmet", "traffic", "airspace"]
FactKind = Literal[
    "metar",
    "taf",
    "pirep",
    "cwa",
    "gairmet",
    "prediction",
    "traffic",
    "timing",
    "rule",
    "freshness",
]
RuleId = Literal[
    "VIS_LT_3",
    "VIS_3_5",
    "CEIL_LT_1000",
    "CEIL_1000_3000",
    "TS_WITHIN_20",
    "NO_DATA",
    "NO_PREDICTION",
    "P_BELOW_GT_30",
    "P_BELOW_GT_60",
    "PIREP_MOD_PLUS",
    "TRAFFIC_NEAR",
    "TRAFFIC_IN_ZONE",
    "TRAFFIC_COVERAGE_GAP",
]

SEVERITY: dict[Color, int] = {"green": 0, "yellow": 1, "red": 2}
SHA256_HEX = r"^[0-9a-f]{64}$"


def worst(*colors: Color) -> Color:
    """Max severity (safety rule 3: combining can only make things more cautious)."""
    return max(colors, key=SEVERITY.__getitem__, default="green")


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- facts & rules
class Fact(Contract):
    """The ONLY thing the briefing LLM sees. Statements are code-generated."""

    id: str = Field(description='Stable id, e.g. "F-METAR-KLAL-202611241853"')
    kind: FactKind
    text: str = Field(description='Code-generated statement: "KLAL visibility 2 mi at 18:53Z"')
    values: dict[str, float | str] = Field(
        description='Every number the LLM may quote, unit in key: {"visibility_mi": 2}'
    )
    source: str = Field(description='"METAR KLAL 241853Z", "SkyCheck weather model v3", ...')
    observed_at: datetime
    raw_ref: str | None = Field(default=None, description="GET /api/raw/{raw_ref}")
    sim: bool = Field(description="Required, no default: every fact states if it is simulated")


class RuleHit(Contract):
    rule_id: RuleId
    color: Color
    message: str = Field(description='"visibility 2 mi, minimum 3 mi"')
    observed: float | str | None = None
    threshold: float | str | None = None
    threshold_source: str = Field(description="From core/thresholds.py, shown in the UI")
    fact_ids: list[str] = Field(default_factory=list)


class SegmentStatus(Contract):
    segment_id: str = Field(description='Undirected, alphabetical idents: "LAL-TPA"')
    valid_at: datetime
    color: Color = Field(
        description=(
            "Max severity of hits; green only if no hits, data fresh and a prediction exists"
        )
    )
    weather_color: Color
    traffic_color: Color
    hits: list[RuleHit] = Field(default_factory=list)
    p_below_limits: float | None = Field(
        default=None, ge=0, le=1, description="Model #1. None -> NO_PREDICTION (at best yellow)"
    )
    stations: list[str] = Field(min_length=1)
    missing_stations: list[str] = Field(
        default_factory=list, description="Assigned stations stale/missing -> NO_DATA (red)"
    )
    borrowed_station: bool = False

    @model_validator(mode="after")
    def _color_is_consistent(self) -> SegmentStatus:
        """Safety rules 2 and 3 enforced at the contract level."""
        expected = worst(self.weather_color, self.traffic_color, *(h.color for h in self.hits))
        if self.color != expected:
            raise ValueError(f"color {self.color} != worst of components/hits ({expected})")
        if self.color == "green" and (self.hits or self.p_below_limits is None):
            raise ValueError("green requires no hits and a prediction (NO_PREDICTION)")
        if self.missing_stations:
            if not set(self.missing_stations) <= set(self.stations):
                raise ValueError("missing_stations must be a subset of stations")
            if self.weather_color != "red":
                raise ValueError("missing stations require weather_color red")
            if not any(h.rule_id == "NO_DATA" and h.color == "red" for h in self.hits):
                raise ValueError("missing stations require a red NO_DATA hit")
        if self.p_below_limits is None and not any(h.rule_id == "NO_PREDICTION" for h in self.hits):
            raise ValueError("p_below_limits None requires a NO_PREDICTION hit")
        return self


# ---------------------------------------------------------------- flights
class FlightSegmentTiming(Contract):
    segment_id: str
    enter_at: datetime
    exit_at: datetime


class Flight(Contract):
    id: str = Field(description='"SIM-102"')
    sim: Literal[True] = True
    route_id: str = Field(description='"ORL-TPA"')
    departure_at: datetime
    cruise_mph: float = Field(ge=120, le=200, description="FDOT plan p.3")
    cruise_alt_ft: int = Field(ge=1000, le=3000, description="FDOT plan p.3")
    timings: list[FlightSegmentTiming]
    status: Color = Field(description="Worst segment color at this flight's ETAs")
    state: Literal["scheduled", "approved", "held", "airborne", "landed"]


# ---------------------------------------------------------------- traffic
class TrackPoint(Contract):
    lat: float
    lon: float
    alt_ft: float | None
    t: datetime


class PredictedPoint(Contract):
    lat: float
    lon: float
    alt_ft: float | None
    t: datetime
    radius_mi: float = Field(ge=0, description="Uncertainty radius")


class TrafficTrack(Contract):
    icao24: str
    callsign: str | None = None
    sim: bool
    positions: list[TrackPoint]
    predicted: list[PredictedPoint] = Field(default_factory=list)
    source: str
    observed_at: datetime


# ---------------------------------------------------------------- alerts & briefing
class Alert(Contract):
    id: str
    kind: Literal["traffic", "weather_change", "feed_stale", "hold_cleared"]
    flight_id: str | None = None
    segment_id: str | None = None
    message: str
    fact_ids: list[str] = Field(default_factory=list)
    created_at: datetime
    seen_by: str | None = None
    seen_at: datetime | None = None
    sim: bool = Field(description="True when the alert concerns a SIM aircraft or flight")


class BriefingSentence(Contract):
    text: str
    fact_ids: list[str] = Field(min_length=1)


class Briefing(Contract):
    flight_id: str
    sim: Literal[True] = Field(default=True, description="Briefings are only for SIM flights")
    generated_at: datetime
    sentences: list[BriefingSentence]
    facts: list[Fact]
    fallback: bool = Field(description="True -> UI shows the fact list, not the sentences")
    fallback_reason: str | None = None
    model: str = Field(description="Gemini model id actually used, or 'mock'")


class PirepExtraction(Contract):
    """Gemini response schema for the PIREP reader. Re-validated in code."""

    location_ident: str | None
    lat: float | None = Field(ge=24.0, le=31.5, description="Florida bounds; outside -> dropped")
    lon: float | None = Field(ge=-88.0, le=-79.5)
    altitude_ft: int | None = Field(ge=0, le=45000)
    hazard: Literal[
        "turbulence",
        "icing",
        "wind_shear",
        "thunderstorm",
        "low_visibility",
        "low_ceiling",
        "other",
        "none",
    ]
    severity: Literal["light", "moderate", "severe", "extreme", "unknown"]
    injection_suspected: bool
    confidence: float = Field(ge=0, le=1)


# ---------------------------------------------------------------- decisions
class AlternativeChoice(Contract):
    departure_at: datetime
    destination: str


class DecisionSnapshot(Contract):
    """Exactly what the dispatcher saw (safety rule 7). Hash with skycheck.hashing."""

    cycle_id: str
    valid_at: datetime
    flight: Flight
    statuses: list[SegmentStatus]
    facts: list[Fact]
    briefing: Briefing | None


class DecisionRequest(Contract):
    """Client input. Identity comes from the demo name+role picker (no real auth, AGENTS.md
    §9): the server re-derives the color, rejects stale snapshots (409) and checks roles."""

    action: Literal["approve", "hold", "override_approve"]
    reason: str | None = None
    hold_reason_code: str | None = None
    user: str = Field(min_length=1)
    role: Literal["dispatcher", "supervisor"]
    confirmed_by: str | None = None
    confirmed_by_role: Literal["supervisor"] | None = None
    alternative: AlternativeChoice | None = None
    shown_snapshot_sha256: str = Field(
        pattern=SHA256_HEX, description="Hash of the snapshot the UI displayed"
    )

    @model_validator(mode="after")
    def _rules(self) -> DecisionRequest:
        if self.action == "hold" and not self.hold_reason_code:
            raise ValueError("hold requires hold_reason_code")
        if self.action == "override_approve":
            if not (self.reason and self.reason.strip()):
                raise ValueError("override requires a typed reason")
            if not self.confirmed_by or self.confirmed_by_role != "supervisor":
                raise ValueError("override requires supervisor confirmation")
            if self.confirmed_by.strip().casefold() == self.user.strip().casefold():
                raise ValueError("supervisor must be a different person (safety rule 6)")
        return self


class Decision(Contract):
    """Server-side record. Never accepted from the client as-is."""

    id: str
    flight_id: str
    request: DecisionRequest
    created_at: datetime
    snapshot: DecisionSnapshot
    snapshot_sha256: str = Field(pattern=SHA256_HEX)


# ---------------------------------------------------------------- freshness
class FeedStatus(Contract):
    feed: FeedName
    ok: bool
    last_success_at: datetime | None
    age_s: float | None
    stale: bool
    error: str | None = None
    max_age_s: float | None = Field(
        default=None,
        description="Staleness limit applied to this feed in this result's mode, in seconds "
        "(replay traffic includes the recording allowance, ADR 0006). Clients use this "
        "instead of their own constant.",
    )
    limit_text: str | None = Field(
        default=None, description='The limit as shown to people, with its source: "6 min"'
    )


class StationObs(Contract):
    """Latest observation per station, straight from the feed (no color logic)."""

    icao: str
    missing: bool = Field(
        description=(
            "Ingest only: absent from the feed answer, feed failed, or station disabled. "
            "Age (90 min) and M fields are judged in core/freshness.py"
        )
    )
    observed_at: datetime | None = None
    age_s: float | None = None
    visibility_mi: float | None = None
    ceiling_ft: int | None = Field(default=None, description="Lowest BKN/OVC/VV; None = none")
    sky_reported: bool = Field(default=False, description="False -> sky condition missing")
    present_weather: list[str] = Field(default_factory=list, description='e.g. ["+TSRA"]')
    raw_text: str | None = None
    raw_ref: str | None = None


class SegmentInfo(Contract):
    segment_id: str
    stations: list[str] = Field(min_length=1)
    borrowed_station: bool = False


class RawEvidence(Contract):
    """One original record exactly as received, served by GET /api/raw/{ref}.

    `text` is untrusted feed data: show it as plain text, never as markup or instructions."""

    ref: str
    feed: FeedName
    observed_at: datetime
    text: str
    sim: bool = False


class CycleResult(Contract):
    """What one worker cycle produced; the public API only ever serves this."""

    cycle_id: str
    generated_at: datetime
    valid_at: datetime = Field(description="The (replay) time the data describes")
    written_at: datetime = Field(
        description="WALL-clock time the worker wrote this result (differs from valid_at in "
        "replay). Consumers age data as (valid_at - t) + (wall_now - written_at)."
    )
    source: Literal["live", "replay"]
    replay_date: str | None = None
    feeds: list[FeedStatus]
    stations: list[StationObs]
    segments: list[SegmentInfo]
    statuses: list[SegmentStatus] = Field(
        default_factory=list,
        description="One per segment, decided by core/ rules; a segment without one is red",
    )
    raw_records: list[RawEvidence] = Field(
        default_factory=list,
        description="Evidence behind this cycle (station METARs, CWA areas) for GET /api/raw",
    )
    flights: list[Flight] = Field(
        default_factory=list,
        description="The day's SIM flights, each colored at its own segment ETAs (core/)",
    )
    flights_error: str | None = Field(
        default=None,
        description="Set when the schedule could not be built: an empty `flights` then means "
        "failure, not an empty day",
    )


class CycleSummary(Contract):
    """What `POST /internal/cycle` answers (the full result goes to the CycleStore)."""

    cycle_id: str
    generated_at: datetime
    valid_at: datetime
    source: Literal["live", "replay"]
    feeds_ok: list[FeedName]
    feeds_failed: list[FeedName]
    stations_missing: list[str]


class SwitchState(Contract):
    """Simulated outages (demo step 5). Persisted next to the CycleResult."""

    feeds: list[str] = Field(default_factory=list, description="Disabled feeds")
    stations: list[str] = Field(default_factory=list, description="Disabled station ICAOs")


class Health(Contract):
    status: Literal["ok"]
    role: Literal["api", "worker"]
    source: Literal["live", "replay"]
    now: datetime
    prototype_notice: str
