"""Training label for the weather model: "below limits" at t + lead.

Below limits = visibility < VIS_MIN, ceiling < CEIL_MIN, or a thunderstorm in present
weather (TS at the station, or VCTS, i.e. within 10 SM, which the TS_WITHIN_20 rule also
counts). The cut-offs are imported from `skycheck.core.thresholds`; no number is copied
here (ADR 0001, owner decisions).

Unknown is not "fine": the state at time T is the newest report at or before T that is no
older than METAR_MAX_AGE (the rule-2 freshness limit). If there is none, or that report is
missing its visibility or sky condition (incl. a ceiling layer without height), the label is
None and the row is excluded from training and evaluation. The number of excluded rows is
reported in `evals/results/weather.json`.

TODO(core.freshness): `skycheck.core.freshness` does not exist on this branch yet. When it
lands, replace `observation_at` / the missing-field check with `core.freshness.check_station`
so the label follows exactly the same rule as the live NO_DATA decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from skycheck.core.thresholds import CEIL_MIN, METAR_MAX_AGE, VIS_MIN
from skycheck.ml.weather_features import StationSeries, WxObs

_UNIT_S = {"s": 1.0, "min": 60.0}
assert VIS_MIN.unit == "mi", VIS_MIN
assert CEIL_MIN.unit == "ft", CEIL_MIN
MAX_AGE_S = METAR_MAX_AGE.value * _UNIT_S[METAR_MAX_AGE.unit]


@dataclass(frozen=True)
class Label:
    below: bool  # any component
    ts: bool
    vis: bool
    ceiling: bool


def label_obs(o: WxObs) -> Label | None:
    """Below-limits components of one report; None when vis or sky is missing."""
    if o.visibility_mi is None or not o.sky_reported:
        return None
    ts = o.ts or o.vcts
    vis = o.visibility_mi < VIS_MIN.value
    ceiling = o.ceiling_ft is not None and o.ceiling_ft < CEIL_MIN.value
    return Label(below=ts or vis or ceiling, ts=ts, vis=vis, ceiling=ceiling)


def observation_at(series: StationSeries | None, at: datetime) -> WxObs | None:
    """The report the rules would use at `at`: newest <= at, not older than METAR_MAX_AGE."""
    if series is None:
        return None
    return series.latest(at.timestamp(), MAX_AGE_S)


def label_at(series: StationSeries | None, at: datetime) -> Label | None:
    o = observation_at(series, at)
    return None if o is None else label_obs(o)
