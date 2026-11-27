"""Shared contracts for SkyCheck I-4 (AGENTS.md §4).

This module is the single source of truth for API types. The front end consumes
generated TypeScript (`pnpm gen:api`). Changing anything here is a `contract:` change:
regenerate the TS types and fix both sides in the same PR.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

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
    "PIREP_UNREADABLE",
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
        rule_ids = {h.rule_id for h in self.hits}
        if not set(self.missing_stations) <= set(self.stations):
            raise ValueError("missing_stations must be a subset of stations")
        if self.missing_stations and (
            self.weather_color != "red"
            or not any(h.rule_id == "NO_DATA" and h.color == "red" for h in self.hits)
        ):
            raise ValueError("missing stations require weather_color=red and a red NO_DATA hit")
        if self.p_below_limits is None and "NO_PREDICTION" not in rule_ids:
            raise ValueError("p_below_limits=None requires a NO_PREDICTION hit (safety rule 2)")
        return self


# ---------------------------------------------------------------- flights
class FlightSegmentTiming(Contract):
    segment_id: str
    enter_at: datetime
    exit_at: datetime


class ApprovedAlternative(Contract):
    """A suggested alternative a human approved, re-evaluated on every served cycle (M9).

    `status` / `segment_colors` are what the server evaluates NOW; if they are no longer green
    the UI shows that color and a weather_change alert fires. SIM only."""

    departure_at: datetime
    destination: str
    route_id: str
    timings: list[FlightSegmentTiming]
    status: Color
    segment_colors: dict[str, Color] = Field(default_factory=dict)
    decision_id: str


class Flight(Contract):
    id: str = Field(description='"SIM-102"')
    sim: Literal[True] = True
    route_id: str = Field(description='"ORL-TPA" (canonical; flown either way)')
    origin: str = Field(description='Route end the flight departs from, e.g. "TPA"')
    destination: str = Field(description='Route end it flies to, e.g. "ORL"')
    departure_at: datetime
    cruise_mph: float = Field(ge=120, le=200, description="FDOT plan p.3")
    cruise_alt_ft: int = Field(ge=1000, le=3000, description="FDOT plan p.3")
    timings: list[FlightSegmentTiming]
    status: Color = Field(description="Worst segment color at this flight's ETAs")
    state: Literal["scheduled", "approved", "held", "airborne", "landed"]
    approved_alternative: ApprovedAlternative | None = Field(
        default=None,
        description="Set when the dispatcher approved a suggested alternative: the flight then "
        "flies THIS departure/destination, not the scheduled one",
    )


class FlightDetail(Contract):
    """A SIM flight with the segment statuses evaluated AT ITS OWN ETAs (M3), not "now"."""

    flight: Flight
    statuses_at_eta: list[SegmentStatus] = Field(
        description="One per timing, in flight order; valid_at = that segment's enter_at"
    )
    facts: list[Fact] = Field(
        default_factory=list,
        description="Facts cited by statuses_at_eta hits (raw links resolve from here)",
    )

    @model_validator(mode="after")
    def _status_is_worst_at_eta(self) -> FlightDetail:
        ids = [t.segment_id for t in self.flight.timings]
        if [s.segment_id for s in self.statuses_at_eta] != ids:
            raise ValueError("statuses_at_eta must match the flight's timings, in order")
        expected = worst(*(s.color for s in self.statuses_at_eta)) if ids else "red"
        alt = self.flight.approved_alternative
        if alt is not None:
            # An approved alternative is the flight now: its re-evaluated status counts too,
            # and can only make the flight more cautious (safety rule 3).
            expected = worst(expected, alt.status)
        if self.flight.status != expected:
            raise ValueError(f"flight status {self.flight.status} != worst at ETAs ({expected})")
        return self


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


class AlternativeOption(Contract):
    """One proposal that passes every check. The dispatcher chooses (rule 6)."""

    departure_at: datetime
    destination: str
    route_id: str
    shift_min: int = Field(description="Departure shift from the scheduled time, minutes")
    status: Color
    timings: list[FlightSegmentTiming]
    summary: str = Field(description='Code-made: "depart 15:45 (+30 min): all segments green"')
    fact_ids: list[str]


class AlternativeEvaluation(Contract):
    """What the server evaluated for the alternative at decision time (inside the hashed
    snapshot, rule 7): the matched option and its per-segment colors."""

    option: AlternativeOption
    segment_colors: dict[str, Color]
    cycle_id: str
    evaluated_at: datetime


class DecisionSnapshot(Contract):
    """Exactly what the dispatcher saw (safety rule 7). Hash with skycheck.hashing."""

    cycle_id: str
    valid_at: datetime
    flight: Flight
    statuses: list[SegmentStatus]
    facts: list[Fact]
    briefing: Briefing | None
    alternative: AlternativeEvaluation | None = None


HoldReasonCode = Literal[
    "weather_at_eta", "no_data", "traffic", "aircraft_or_crew", "vertiport", "other"
]
Role = Literal["dispatcher", "supervisor"]


class DecisionRequest(Contract):
    """Client input. Identity comes from the demo name+role picker (no real auth, AGENTS.md
    §9): the server re-derives the color, rejects stale snapshots (409) and checks roles."""

    action: Literal["approve", "hold", "override_approve"]
    reason: str | None = None
    hold_reason_code: HoldReasonCode | None = None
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


class RosterUser(Contract):
    """Server-side demo roster (no real auth, AGENTS.md §9). Supervisors confirm overrides."""

    name: str
    role: Role


class BriefingView(Contract):
    """What the flight panel shows, plus the hash the UI echoes back when deciding."""

    snapshot: DecisionSnapshot
    snapshot_sha256: str = Field(pattern=SHA256_HEX, description="sha256_of(snapshot)")
    allowed_actions: list[Literal["approve", "hold", "override_approve"]] = Field(
        description="Code-decided by the current color (red -> hold or override only)"
    )
    approve_needs_reason: bool = Field(description="True on yellow (typed reason required)")


class SeenRequest(Contract):
    user: str = Field(min_length=1)
    role: Role


class Decision(Contract):
    """Server-side record. Never accepted from the client as-is."""

    id: str
    flight_id: str
    request: DecisionRequest
    created_at: datetime
    snapshot: DecisionSnapshot
    snapshot_sha256: str = Field(pattern=SHA256_HEX)
    integrity_ok: bool = Field(
        default=True,
        description="False when the stored row no longer matches its hash or its alternative "
        "(the log shows it; flights depending on it are never served)",
    )


# ---------------------------------------------------------------- freshness
class FeedStatus(Contract):
    feed: FeedName
    ok: bool
    last_success_at: datetime | None
    age_s: float | None
    stale: bool
    error: str | None = None


class StationObs(Contract):
    """Latest observation per station, straight from the feed (no color logic)."""

    icao: str
    missing: bool = Field(description="No usable METAR in the feed -> NO_DATA downstream")
    observed_at: datetime | None = None
    age_s: float | None = None
    visibility_mi: float | None = None
    ceiling_ft: int | None = Field(default=None, description="Lowest BKN/OVC/VV; None = none")
    sky_reported: bool = Field(default=False, description="False -> sky condition missing")
    present_weather: list[str] = Field(default_factory=list, description='e.g. ["+TSRA"]')
    raw_text: str | None = None
    raw_ref: str | None = None
    lat: float | None = Field(default=None, description="Station position (map markers)")
    lon: float | None = None


class RawRecordOut(Contract):
    """An original feed record, served by `GET /api/raw/{ref}` (evidence for a Fact)."""

    ref: str
    feed: FeedName
    observed_at: datetime
    payload: str = Field(description="Original text or JSON, unmodified")
    sim: bool = False


class HazardArea(Contract):
    """A CWA / G-AIRMET / convective polygon in force at `valid_at` (storm-cells layer)."""

    id: str
    feed: Literal["cwa", "gairmet"]
    hazard: str = Field(description='Normalized hazard, e.g. "ts", "ifr", "turb"')
    geometry: dict[str, Any] = Field(description="GeoJSON Polygon or MultiPolygon (lon, lat)")
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    raw_ref: str | None = None


class PirepView(Contract):
    """A PIREP after the reader (M8). Untrusted text never leaves `raw_ref`; only validated
    fields are used, and anything invalid or suspicious is flagged, never applied."""

    id: str
    raw_ref: str | None = None
    observed_at: datetime
    extraction: PirepExtraction | None = Field(
        default=None, description="None when the reader output failed validation"
    )
    status: Literal["applied", "ignored", "dropped", "flagged"] = Field(
        description="applied: validated mod+ near a segment; ignored: valid but not relevant;"
        " dropped: invalid output; flagged: injection suspected (also never applied)"
    )
    reason: str
    segment_ids: list[str] = Field(default_factory=list, description="Segments it raised")
    sim: bool = Field(
        default=False, description="True for the staged demo PIREP (never recorded data)"
    )


class HorizonStatuses(Contract):
    """Segment statuses at a time-slider offset (M5): Now / +1 h / +2 h / +3 h."""

    offset_min: int = Field(ge=0, le=180)
    valid_at: datetime
    statuses: list[SegmentStatus]


class SegmentInfo(Contract):
    segment_id: str
    stations: list[str] = Field(min_length=1)
    borrowed_station: bool = False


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
    run_id: str | None = Field(
        default=None,
        description="Identity of the run (a replay start, a restart, a rewind) this result "
        "belongs to. Human decisions apply only within the run they were made in (ADR 0010).",
    )
    feeds: list[FeedStatus]
    stations: list[StationObs]
    segments: list[SegmentInfo]
    statuses: list[SegmentStatus] = Field(
        default_factory=list, description="Code-decided colors; a segment absent here is red"
    )
    facts: list[Fact] = Field(
        default_factory=list, description="Id-tagged facts every RuleHit.fact_ids points into"
    )
    hazards: list[HazardArea] = Field(default_factory=list)
    raw: list[RawRecordOut] = Field(
        default_factory=list, description="Raw records referenced by facts (raw_ref)"
    )
    flights: list[FlightDetail] = Field(
        default_factory=list, description="SIM flights of the replay/live day (M3)"
    )
    traffic: list[TrafficTrack] = Field(
        default_factory=list,
        description="Observed aircraft (with 2-10 min predictions) and SIM taxis (sim=true)",
    )
    traffic_label: str | None = Field(
        default=None,
        description='Source/date shown beside the traffic layer, e.g. "traffic recorded 18 Jun'
        ' 2026 (adsb.lol, ODbL)"',
    )
    pireps: list[PirepView] = Field(default_factory=list)
    horizons: list[HorizonStatuses] = Field(
        default_factory=list,
        description="Statuses at +60/+120/+180 min (slider). Offset 0 is `statuses`.",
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


# --- M9: Accuracy tab, Replay, Suggest alternative, Ask a question ---------------------


class AccuracyMetric(Contract):
    name: str = Field(description='e.g. "missed_danger_rate"; the UI lists it first')
    label: str = Field(description='Plain words: "Missed danger (said OK, was below limits)"')
    value: float | None
    unit: Literal["ratio", "pct", "mi", "ft", "s", "min", "count"]
    better: Literal["lower", "higher"]
    target: float | None = None
    baseline: float | None = None
    baseline_label: str | None = None
    met: bool | None = None


class AccuracyEval(Contract):
    id: str = Field(
        description='"weather", "traffic_model", "traffic", "briefing", "pirep", "injection"'
    )
    title: str
    model: str | None
    provider: str | None = None
    test_period: str = Field(description='"2026-06-01 to 2026-10-31" or the run date')
    set_size: int | None
    generated_at: datetime | None
    metrics: list[AccuracyMetric] = Field(description="Missed danger first when the eval has it")
    targets_met: bool | None
    notes: list[str] = Field(default_factory=list)
    file: str = Field(description="evals/results/<file>.json the numbers come from")


class AccuracyReport(Contract):
    evals: list[AccuracyEval]


class ReplayRequest(Contract):
    date: str | None = Field(default=None, description="YYYY-MM-DD recorded day; null = live")
    speed: float = Field(default=1.0, ge=1.0, le=10.0)
    start_at: datetime | None = Field(
        default=None, description="UTC; default the day's first record"
    )


class ReplayState(Contract):
    mode: Literal["live", "replay"]
    date: str | None
    speed: float
    now: datetime
    available_dates: list[str]


class AlternativesResponse(Contract):
    flight_id: str
    options: list[AlternativeOption] = Field(max_length=2)
    searched: int = Field(description="Candidates checked")
    note: str | None = Field(default=None, description='"no option passes every check"')
    facts: list[Fact] = Field(
        default_factory=list,
        description="Code-made facts (F-ALT-...) the options' fact_ids point at",
    )


class QuestionRequest(Contract):
    question: str = Field(min_length=1, max_length=500)


class WhatIf(Contract):
    """A code-computed scenario the answer may cite (timing + rules re-run)."""

    departure_at: datetime
    destination: str
    color: Color
    segment_colors: dict[str, Color]
    fact_ids: list[str]


class Answer(Contract):
    flight_id: str
    question: str
    generated_at: datetime
    sentences: list[BriefingSentence]
    facts: list[Fact]
    what_if: WhatIf | None
    fallback: bool
    fallback_reason: str | None
    model: str
