"""Every cut-off SkyCheck uses, with where it comes from (safety rule 9).

Nothing else may hard-code these numbers. The UI shows `source` wherever a threshold
is explained. Sources:
  - "FDOT plan p.N"            from docs/fdot-aam-business-plan.pdf
  - "SkyCheck spec"            from docs/skycheck-spec.pdf
  - "FAA VFR/MVFR - CONFIRM"   standard categories, not yet confirmed against FAA text
  - "TEAM DEMO SETTING"        chosen by the team; not an FAA or FDOT standard
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, get_args

ThresholdSource = Literal[
    "FDOT plan p.3",
    "FDOT plan p.26",
    "SkyCheck spec",
    "FAA VFR/MVFR - CONFIRM",
    "TEAM DEMO SETTING",
]


@dataclass(frozen=True)
class Threshold:
    value: float
    unit: str
    source: ThresholdSource

    def __post_init__(self) -> None:
        if self.source not in get_args(ThresholdSource):
            raise ValueError("threshold source must be one of the documented labels")
        if isinstance(self.value, bool) or not math.isfinite(self.value):
            raise ValueError("threshold value must be finite")
        if not self.unit.strip():
            raise ValueError("threshold unit must be nonempty")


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
# Conservative numerical comparison allowance (~1.6 mm), not a changed weather
# limit. Covers floating-point boundary uncertainty in the geometry calculation.
GEOMETRY_DISTANCE_TOLERANCE = Threshold(0.000001, "mi", TEAM)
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
# Replay: a recording older than this before `at` counts as an outage.
REPLAY_MAX_GAP_WEATHER = Threshold(30, "min", TEAM)
REPLAY_MAX_GAP_TRAFFIC = Threshold(300, "s", TEAM)  # recorder polls traffic every 60 s
# Extra traffic age allowed in REPLAY only (ADR 0006). A replayed cycle uses the latest
# recorded snapshot, which is already up to one recording interval old; with the anonymous
# OpenSky budget the recorder can only poll every 86400 s / 400 credits = 216 s
# (docs/data-sources.md). Live mode never gets this allowance.
REPLAY_TRAFFIC_ALLOWANCE = Threshold(216, "s", TEAM)

# --- traffic alert zone (shown on screen as a team setting) ---
ALERT_LATERAL = Threshold(1.0, "mi", TEAM)
ALERT_VERTICAL = Threshold(500, "ft", TEAM)
TRAFFIC_LOOKAHEAD_MIN = Threshold(2, "min", SPEC)
TRAFFIC_LOOKAHEAD_MAX = Threshold(10, "min", SPEC)

# --- aircraft envelope (timing math) ---
CRUISE_MPH_MIN = Threshold(120, "mph", FDOT_P3)
CRUISE_MPH_MAX = Threshold(200, "mph", FDOT_P3)
CRUISE_ALT_MIN = Threshold(1000, "ft", FDOT_P3)
CRUISE_ALT_MAX = Threshold(3000, "ft", FDOT_P3)

# --- SIM schedule size (ADR 0008) ---
# FDOT plan p.39 (PDF p.21): 220K-1.4M AAM passenger trips in 2027 = ~600-3,800 a day across
# the whole network. At an assumed 4 seats that is ~150-950 flights a day, far more than a
# dispatcher queue can show, so the demo day is a modest slice. Not an FDOT figure.
DEMO_FLIGHTS_PER_DAY = Threshold(40, "flights", TEAM)
DEMO_FIRST_DEPARTURE_HOUR = Threshold(6, "hour", TEAM)  # local (America/New_York)
DEMO_LAST_DEPARTURE_HOUR = Threshold(21, "hour", TEAM)
# Share of the day's flights per route. TEAM DEMO SETTING: the plan gives no split, only
# that Orlando-Space Coast, Orlando-Tampa and Orlando-SunTrax have the largest volumes.
DEMO_ROUTE_WEIGHTS: dict[str, int] = {"ORL-TPA": 30, "ORL-SPC": 30, "ORL-STX": 25, "TPA-STX": 15}


_SECONDS_PER_UNIT = {"s": 1, "min": 60}


def seconds(t: Threshold) -> float:
    """A time threshold in seconds. An unknown unit raises instead of guessing."""
    if t.unit not in _SECONDS_PER_UNIT:
        raise ValueError(f"threshold unit {t.unit!r} is not a time unit")
    return t.value * _SECONDS_PER_UNIT[t.unit]


METAR_MAX_AGE_S = seconds(METAR_MAX_AGE)


def feed_max_age_s(feed: str, source: str = "live") -> float:
    """Staleness limit in seconds: traffic = TRAFFIC_MAX_AGE, the rest FEED_FETCH_MAX_AGE.

    Only `source == "replay"` adds REPLAY_TRAFFIC_ALLOWANCE to traffic. Any other value,
    including a forgotten argument, gets the strict live limit.
    """
    if feed != "traffic":
        return seconds(FEED_FETCH_MAX_AGE)
    limit = seconds(TRAFFIC_MAX_AGE)
    if source == "replay":
        limit += seconds(REPLAY_TRAFFIC_ALLOWANCE)
    return limit


def feed_limit_text(feed: str, source: str = "live") -> str:
    """The limit as shown in a hit message, naming the replay allowance when it applies."""
    total = feed_max_age_s(feed, source) / 60
    if feed == "traffic" and source == "replay":
        base = seconds(TRAFFIC_MAX_AGE) / 60
        extra = seconds(REPLAY_TRAFFIC_ALLOWANCE) / 60
        return (
            f"{total:g} min ({base:g} min + {extra:g} min replay recording allowance, "
            f"{REPLAY_TRAFFIC_ALLOWANCE.source})"
        )
    return f"{total:g} min"
