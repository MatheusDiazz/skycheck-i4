"""The weather model as the cycle sees it: `(segment, valid_at) -> p_below_limits`.

ADR 0007: the product colour is max(current-observation rules, model). This module only
supplies the model's number and the evidence fact; `core/rules.py` turns the number into hits
and colours. ANY problem (artifact missing or corrupt, station unknown, no recent METAR, lead
outside 0..180 min, exception) gives `p=None` and the segment is at best yellow
`NO_PREDICTION`. Nothing here ever returns NaN or a default probability, and nothing here can
lower a colour (rule 3).

History (no state on disk, replay stays deterministic): the model reads the METARs inside the
latest METAR payload. The live request asks `hours=4`; the demo-day pack's snapshots carry the
same 4 h look-back (`scripts/build_demo_day.py`), so a cycle at time `now` always sees the same
history in live and in replay.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from skycheck.contracts import Fact, SegmentInfo
from skycheck.core import fact_ids, rules
from skycheck.core import thresholds as th
from skycheck.ingest.source import FeedResult
from skycheck.ml.weather_features import WxObs, obs_from_awc_json
from skycheck.ml.weather_model import (
    DEFAULT_ARTIFACT,
    MAX_LEAD_MIN,
    WeatherModel,
    WeatherModelError,
)

LOG = logging.getLogger(__name__)


@lru_cache(maxsize=4)
def _load(path: str) -> WeatherModel:
    return WeatherModel.load(path)  # failures raise and are NOT cached (retried next cycle)


def load_weather_model(path: Path | None) -> WeatherModel | None:
    """The artifact at `path` (default: the committed one), loaded once per process."""
    try:
        return _load(str(path or DEFAULT_ARTIFACT))
    except WeatherModelError as exc:
        LOG.error("weather model unavailable, every segment is NO_PREDICTION: %s", exc)
        return None
    except Exception:  # never let a loader bug take down the cycle
        LOG.exception("weather model failed to load, every segment is NO_PREDICTION")
        return None


def history_from_metars(metar: FeedResult) -> list[WxObs]:
    """Parsed observations of every METAR record in the payload (unreadable ones skipped)."""
    if not metar.ok:
        return []
    out: list[WxObs] = []
    skipped = 0
    for rec in metar.records:
        try:
            out.append(obs_from_awc_json(json.loads(rec.payload)))
        except (ValueError, TypeError, AttributeError):
            skipped += 1
    if skipped:
        LOG.warning("weather model history: skipped %d unreadable METAR records", skipped)
    return out


@dataclass(frozen=True)
class Forecast:
    p_below_limits: float | None
    cause: str | None
    fact: Fact | None = None  # the model fact the rule hit cites; None when there is no p


NO_FORECAST = Forecast(None, None)


class Forecaster:
    """Predictions for one cycle at time `now`. Cached per (segment, minute) so every status
    that cites `F-PRED-<segment>-<minute>` gets the same number and the same fact."""

    def __init__(
        self,
        model: WeatherModel | None,
        history: list[WxObs],
        now: datetime,
        segments: list[SegmentInfo],
    ) -> None:
        self._model = model
        self._history = history
        self._now = now
        self._stations = {s.segment_id: list(s.stations) for s in segments}
        self._cache: dict[tuple[str, str], Forecast] = {}

    @property
    def facts(self) -> dict[str, Fact]:
        return {f.fact.id: f.fact for f in self._cache.values() if f.fact is not None}

    def __call__(self, segment_id: str, valid_at: datetime) -> Forecast:
        """Forecast for `segment_id` at `valid_at` (a time before `now` counts as now)."""
        at = max(valid_at, self._now)
        key = (segment_id, f"{at.astimezone(UTC):%Y%m%d%H%M}")
        if key not in self._cache:
            self._cache[key] = self._compute(segment_id, at)
        return self._cache[key]

    def _compute(self, segment_id: str, at: datetime) -> Forecast:
        lead_min = (at - self._now).total_seconds() / 60.0
        if self._model is None or lead_min > MAX_LEAD_MIN:
            return NO_FORECAST  # no model, or beyond its horizon: unknown, not "fine"
        try:
            stations = self._stations[segment_id]
            pred = self._model.predict_segment(self._history, stations, self._now, lead_min)
            p = float(pred.p_below_limits)
            if not (math.isfinite(p) and 0.0 <= p <= 1.0):
                raise WeatherModelError(f"non-probability {p!r}")
        except Exception as exc:  # any failure -> NO_PREDICTION, never green
            LOG.warning("no prediction for %s at %s: %s", segment_id, at, exc)
            return NO_FORECAST
        pct = rules.prediction_pct(p)
        cause_word = {
            "thunderstorm": "thunderstorm",
            "visibility": "low visibility",
            "ceiling": "low ceiling",
        }[pred.cause]
        at_z = f"{at.astimezone(UTC):%H:%MZ}"
        fact = Fact(
            id=fact_ids.prediction(segment_id, at),
            kind="prediction",
            text=(
                f"Weather model: {pct}% chance of below-limits weather ({cause_word}) on "
                f"{segment_id} at {at_z}, highest at {pred.worst_station}"
            ),
            values={
                "probability_pct": pct,
                "lead_min": round(lead_min),
                "yellow_limit_pct": round(th.P_BELOW_YELLOW.value * 100),
                "red_limit_pct": round(th.P_BELOW_RED.value * 100),
                "valid_at_z": at_z,
                "segment_id": segment_id,
                "cause": pred.cause,
                "station": pred.worst_station,
                "model_version": pred.model_version,
            },
            source=self._model.source,
            observed_at=self._now,
            raw_ref=None,
            sim=False,
        )
        return Forecast(p, pred.cause, fact)
