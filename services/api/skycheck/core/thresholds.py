"""Every cut-off SkyCheck uses, with where it comes from (safety rule 9).

Nothing else may hard-code these numbers. The UI shows `source` wherever a threshold
is explained. Sources:
  - "FDOT plan p.N"            from docs/fdot-aam-business-plan.pdf
  - "SkyCheck spec"            from docs/skycheck-spec.pdf
  - "FAA VFR/MVFR - CONFIRM"   standard categories, not yet confirmed against FAA text
  - "TEAM DEMO SETTING"        chosen by the team; not an FAA or FDOT standard
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

ThresholdSource = Literal[
    "FDOT plan p.3",
    "FDOT plan p.26",
    "SkyCheck spec",
    "FAA VFR/MVFR - CONFIRM",
    "TEAM DEMO SETTING",
]
ALLOWED_SOURCES: frozenset[str] = frozenset(get_args(ThresholdSource))


@dataclass(frozen=True)
class Threshold:
    value: float
    unit: str
    source: ThresholdSource

    def __post_init__(self) -> None:
        if self.source not in ALLOWED_SOURCES:  # runtime guard on top of the type
            raise ValueError(f"unknown threshold source {self.source!r}")


FDOT_P3: ThresholdSource = "FDOT plan p.3"
FDOT_P26: ThresholdSource = "FDOT plan p.26"
SPEC: ThresholdSource = "SkyCheck spec"
FAA_CONFIRM: ThresholdSource = "FAA VFR/MVFR - CONFIRM"
TEAM: ThresholdSource = "TEAM DEMO SETTING"

# --- weather colors (README color table) ---
VIS_MIN = Threshold(3, "mi", FDOT_P26)  # below -> red
VIS_GREEN = Threshold(5, "mi", FAA_CONFIRM)  # 3..5 -> yellow
CEIL_MIN = Threshold(1000, "ft", FAA_CONFIRM)  # below -> red
CEIL_GREEN = Threshold(3000, "ft", FAA_CONFIRM)  # 1000..3000 -> yellow
TS_RADIUS = Threshold(20, "mi", SPEC)  # thunderstorm within -> red
# METAR "VC" (vicinity) means 5-10 SM from the station; a VCTS at a neighbour station counts
# if the station is within TS_RADIUS + this of the segment (outer edge, conservative).
VCTS_RADIUS = Threshold(10, "mi", FAA_CONFIRM)  # FAA METAR coding (FMH-1), CONFIRM
# A plain "TS" at a station means the storm is within ~5 mi of it (FMH-1), not on top of it:
# a neighbour TS counts when the station is within TS_RADIUS + this of the segment. ADR 0004.
TS_AT_STATION_RADIUS = Threshold(5, "mi", FAA_CONFIRM)
P_BELOW_YELLOW = Threshold(0.30, "probability", SPEC)  # > -> yellow
P_BELOW_RED = Threshold(0.60, "probability", TEAM)  # > -> red

# --- freshness (safety rule 2) ---
METAR_MAX_AGE = Threshold(90, "min", SPEC)
TRAFFIC_MAX_AGE = Threshold(360, "s", TEAM)  # 5-min cycle + 60 s margin (ADR 0002)
# A feed whose last successful fetch is older than this is stale (top bar turns red).
FEED_FETCH_MAX_AGE = Threshold(15, "min", TEAM)  # = 3 missed 5-min cycles
# A last-success time this far in the future is clock skew, not freshness: negatives within
# the tolerance clamp to 0, anything beyond counts as stale.
FUTURE_AGE_TOLERANCE = Threshold(5, "s", TEAM)  # clock jitter; beyond this, future = stale
FUTURE_AGE_TOLERANCE_S = float(FUTURE_AGE_TOLERANCE.value)
# A traffic snapshot older than this (but within TRAFFIC_MAX_AGE) is a coverage gap: yellow
# TRAFFIC_COVERAGE_GAP, not red (AGENTS.md rule 2: "a partial coverage gap is yellow").
TRAFFIC_GAP_AGE = Threshold(120, "s", TEAM)
# Replay: a recording older than this before `at` counts as an outage.
REPLAY_MAX_GAP_WEATHER = Threshold(30, "min", TEAM)
REPLAY_MAX_GAP_TRAFFIC = Threshold(300, "s", TEAM)  # recorder polls traffic every 60 s

# --- traffic alert zone (shown on screen as a team setting) ---
ALERT_LATERAL = Threshold(1.0, "mi", TEAM)
ALERT_VERTICAL = Threshold(500, "ft", TEAM)
# The spec predicts 2-10 min ahead; the check also covers now..2 min, so a close call is not
# dropped in its last 2 minutes (M7 close-call eval, ADR 0009). More cautious only.
TRAFFIC_LOOKAHEAD_MIN = Threshold(0, "min", TEAM)
TRAFFIC_LOOKAHEAD_MAX = Threshold(10, "min", SPEC)
TRAFFIC_LOOKAHEAD_STEP = Threshold(1, "min", TEAM)  # CPA is exact between these steps
# "near" (yellow, advisory) = within this many times the alert zone, laterally and vertically.
ALERT_NEAR_FACTOR = Threshold(3, "x", TEAM)
# Entry/exit points get extra weight: a CPA within this radius of one widens the lateral zone.
ENTRY_EXIT_WEIGHT_RADIUS = Threshold(2, "mi", TEAM)
ENTRY_EXIT_ZONE_FACTOR = Threshold(1.5, "x", TEAM)
# Dead-reckoning uncertainty radius = BASE + PER_MIN x horizon (0.55 mi @2 min, 1.75 mi @10 min).
# NOT the 90 %-coverage radii in evals/results/traffic_model.json (5.6 mi @2 .. 24 mi @10 min):
# those would put every aircraft within ~25 mi "in zone" and drown the dispatcher in alerts. This
# is an alerting setting, not a calibrated confidence interval (ADR to follow with the eval).
DR_RADIUS_BASE = Threshold(0.25, "mi", TEAM)
DR_RADIUS_PER_MIN = Threshold(0.15, "mi/min", TEAM)
# Dead reckoning needs >= 2 fixes this far apart, both within the lookback of the newest fix.
DR_MIN_SPAN = Threshold(20, "s", TEAM)
DR_TARGET_SPAN = Threshold(60, "s", TEAM)  # velocity from the fix closest to 60 s before newest
# >= TRAFFIC_MAX_AGE, so any two fresh fixes (both within the fresh window) give a velocity.
DR_LOOKBACK = Threshold(360, "s", TEAM)
# Learned-model radii (up to ~17 mi @10 min) are capped at these when testing in_zone / near, so
# a huge uncertainty becomes advisory "near" instead of flooding red. Dead-reckoning radii are
# NEVER capped, so a dead-reckoning in_zone is never lost (DR @10 min stays below the cap).
CONFLICT_RADIUS_CAP = Threshold(2, "mi", TEAM)
CONFLICT_NEAR_RADIUS_CAP = Threshold(4, "mi", TEAM)
# A fresh aircraft without a usable velocity (one fix, or fixes too far apart) is never skipped
# (rule 2: unknown is cautious). It is held at its newest fix with a radius growing at this
# speed (2 mi/min ~ 104 kt) x minutes since that fix, capped like learned radii
# (CONFLICT_RADIUS_CAP / CONFLICT_NEAR_RADIUS_CAP), so near the taxi it is at least "near".
TRAFFIC_UNKNOWN_SPEED_MI_MIN = Threshold(2, "mi/min", TEAM)

# --- traffic layer (M6): which aircraft are drawn and how much history a track keeps ---
TRAFFIC_MAX_ALT_FT = Threshold(10000, "ft", TEAM)  # above this: not air-taxi relevant, dropped
TRAFFIC_MAX_TRACKS = Threshold(300, "tracks", TEAM)  # payload bound (nearest the corridor first)
TRAFFIC_HISTORY_S = Threshold(360, "s", TEAM)  # fixes kept per track (6 min, model lookback)

# --- aircraft envelope (timing math) ---
CRUISE_MPH_MIN = Threshold(120, "mph", FDOT_P3)
CRUISE_MPH_MAX = Threshold(200, "mph", FDOT_P3)
CRUISE_ALT_MIN = Threshold(1000, "ft", FDOT_P3)
CRUISE_ALT_MAX = Threshold(3000, "ft", FDOT_P3)

# --- hazard polygons (CWA / G-AIRMET) ---
# A G-AIRMET snapshot is issued every 3 h and stands until the next one: in force on [t, t+3h).
GAIRMET_SNAPSHOT_SPAN = Threshold(3, "h", TEAM)
# Polygons whose bounding box is further than this outside the corridor box are skipped (and the
# PIREP query box is widened by it). Must be >= TS_RADIUS in miles in BOTH directions (tested).
BBOX_MARGIN_DEG = Threshold(0.5, "deg", TEAM)

# --- "Suggest alternative" search (core/alternatives.py; it only proposes, rule 6) ---
ALT_SHIFT_STEP = Threshold(15, "min", SPEC)  # departure shifts in steps of 15 min ...
ALT_SHIFT_MAX = Threshold(60, "min", SPEC)  # ... up to +-60 min
ALT_SHIFTS_MIN: tuple[int, ...] = tuple(
    range(int(ALT_SHIFT_STEP.value), int(ALT_SHIFT_MAX.value) + 1, int(ALT_SHIFT_STEP.value))
)  # (15, 30, 45, 60)
# No proposed departure earlier than now + this (time to brief, board and launch).
ALT_MIN_LEAD = Threshold(10, "min", TEAM)
ALT_MAX_OPTIONS = Threshold(2, "options", SPEC)  # "returns 1-2 options"

# --- PIREPs (M8, rule PIREP_MOD_PLUS: a validated moderate-or-worse report raises to yellow) ---
PIREP_RADIUS = Threshold(20, "mi", TEAM)  # report within this of the segment line
PIREP_MAX_AGE = Threshold(60, "min", TEAM)  # older reports no longer raise a segment
# Air taxis cruise 1,000-3,000 ft (FDOT plan p.3); reports above this are not about their air.
# PIREP altitudes are MSL; the corridor is near sea level, so MSL ~ AGL here.
PIREP_MAX_ALT = Threshold(5000, "ft", TEAM)
# Longest raw PIREP the reader accepts (real IEM summer-2025 PIREPs are under 300 chars).
PIREP_MAX_CHARS = Threshold(600, "chars", TEAM)

# --- Q&A what-if (M9): scenarios further than this from now are not computed ---
QA_WHATIF_MAX_SHIFT = Threshold(360, "min", TEAM)  # +-6 h around now

# --- SIM schedule (docs/decisions/0005-sim-schedule.md). Demo sizing, not an FDOT number. ---
SIM_FLIGHTS_PER_DAY = Threshold(32, "flights", TEAM)  # demo-friendly; plan p.39 gives the mix


def feed_max_age_s(feed: str) -> float:
    """Staleness limit in seconds: traffic = TRAFFIC_MAX_AGE, the rest FEED_FETCH_MAX_AGE."""
    t = TRAFFIC_MAX_AGE if feed == "traffic" else FEED_FETCH_MAX_AGE
    return t.value * {"s": 1, "min": 60}[t.unit]
