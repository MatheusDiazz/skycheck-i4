"""Weather model #1 inference: P(below limits) at a station or segment, t + 0..180 min.

Loads the versioned artifact written by `models/weather/train.py`:
`weather-vN.meta.json` + `weather-vN.ubj` (+ three cause models). Every file's SHA-256 is
checked against the metadata; anything missing, corrupt or inconsistent raises
`WeatherModelError`. The cycle must map that to `p_below_limits=None` (rule NO_PREDICTION,
at best yellow). Nothing here ever returns a default probability.

This module decides no colors. `core/rules.py` turns `p_below_limits` into a color with
P_BELOW_YELLOW / P_BELOW_RED from `core/thresholds.py`. The prediction can only add
caution (rule 3): `predict_segment` takes the MAX over the segment's stations.

Determinism: XGBoost inference with a fixed thread count over the same features gives the
same float; the input order of observations does not matter (they are sorted by time).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import numpy as np

from skycheck.contracts import Fact
from skycheck.core import fact_ids
from skycheck.core.thresholds import METAR_MAX_AGE
from skycheck.ml.weather_features import (
    FEATURE_SET_VERSION,
    WxObs,
    build_features,
    feature_names,
    group_by_station,
)

Cause = Literal["thunderstorm", "visibility", "ceiling"]
CAUSE_KEYS: dict[str, Cause] = {"ts": "thunderstorm", "vis": "visibility", "ceiling": "ceiling"}
MAX_LEAD_MIN = 180.0
NTHREAD = 1  # inference is tiny; one thread is fastest and fully deterministic
_UNIT_S = {"s": 1.0, "min": 60.0}
_MAX_AGE_S = METAR_MAX_AGE.value * _UNIT_S[METAR_MAX_AGE.unit]

DEFAULT_ARTIFACT = Path(__file__).resolve().parents[4] / "models" / "artifacts" / "weather-v1"


class WeatherModelError(RuntimeError):
    """The model cannot give a prediction. Callers map this to p_below_limits=None."""


@dataclass(frozen=True)
class Prediction:
    station: str
    issue_time: datetime
    lead_min: float
    p_below_limits: float
    cause: Cause
    cause_probs: dict[str, float]
    model_version: str


@dataclass(frozen=True)
class SegmentPrediction:
    p_below_limits: float  # max over stations
    cause: Cause  # cause at the worst station
    worst_station: str
    lead_min: float
    issue_time: datetime
    model_version: str
    by_station: tuple[Prediction, ...]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class WeatherModel:
    def __init__(self, meta: dict[str, Any], boosters: dict[str, Any]) -> None:
        self.meta = meta
        self._boosters = boosters
        self.version = f"v{int(meta['version'])}"
        self.model_id: str = str(meta["model"])
        self.source: str = str(meta["source_label"])
        self.stations: list[str] = list(meta["stations"])
        self.coords: dict[str, tuple[float, float]] = {
            k: (float(v[0]), float(v[1])) for k, v in meta["station_coords"].items()
        }
        self.leads_h: list[int] = sorted(int(x) for x in meta["leads_h"])
        self.features: list[str] = list(meta["features"])

    # ---------------------------------------------------------------- loading
    @classmethod
    def load(cls, path: str | Path = DEFAULT_ARTIFACT) -> WeatherModel:
        """Load from `.../weather-vN` (stem), its `.meta.json`, or its `.ubj` file."""
        p = Path(path)
        name = p.name
        for suffix in (".meta.json", ".ubj"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        meta_path = p.parent / f"{name}.meta.json"
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise WeatherModelError(f"weather model metadata unreadable: {meta_path}") from exc
        if not isinstance(meta, dict):
            raise WeatherModelError(f"weather model metadata is not an object: {meta_path}")
        try:
            import xgboost as xgb

            if int(meta["feature_set_version"]) != FEATURE_SET_VERSION:
                raise WeatherModelError(
                    f"artifact feature set v{meta['feature_set_version']} != code "
                    f"v{FEATURE_SET_VERSION}"
                )
            if list(meta["features"]) != feature_names(list(meta["stations"])):
                raise WeatherModelError("artifact feature list differs from the code's")
            boosters: dict[str, Any] = {}
            for key, info in meta["files"].items():
                fpath = meta_path.parent / str(info["name"])
                if not fpath.exists():
                    raise WeatherModelError(f"weather model file missing: {fpath}")
                if _sha256(fpath) != info["sha256"]:
                    raise WeatherModelError(f"weather model file corrupt (sha256): {fpath}")
                b = xgb.Booster()
                b.load_model(str(fpath))
                b.set_param({"nthread": NTHREAD})
                boosters[key] = b
            needed = {"main", *(f"cause_{c}" for c in CAUSE_KEYS)}
            if not needed <= set(boosters):
                raise WeatherModelError(f"weather model files missing: {needed - set(boosters)}")
            return cls(meta, boosters)
        except WeatherModelError:
            raise
        except Exception as exc:  # any decode/shape problem: no model, never a default
            raise WeatherModelError(f"weather model failed to load: {exc}") from exc

    # ---------------------------------------------------------------- inference
    def predict_matrix(self, X: np.ndarray, which: str = "main") -> np.ndarray:
        """Raw booster output for a feature matrix in `self.features` order (evals)."""
        import xgboost as xgb

        dm = xgb.DMatrix(X, feature_names=self.features, missing=np.nan, nthread=NTHREAD)
        out = np.asarray(self._boosters[which].predict(dm), dtype=np.float64)
        if not np.all(np.isfinite(out)) or np.any(out < 0) or np.any(out > 1):
            raise WeatherModelError("weather model produced a non-probability")
        return out

    def _bracket(self, lead_min: float) -> list[int]:
        if not math.isfinite(lead_min) or lead_min < 0 or lead_min > MAX_LEAD_MIN:
            raise WeatherModelError(f"lead {lead_min} min outside 0..{MAX_LEAD_MIN:g}")
        h = lead_min / 60.0
        lo = max(x for x in self.leads_h if x <= h)
        hi = min(x for x in self.leads_h if x >= h)
        return sorted({lo, hi})

    def predict(
        self,
        history: Sequence[WxObs],
        station_icao: str,
        issue_time: datetime,
        lead_min: float,
    ) -> Prediction:
        """P(below limits) at `station_icao` at issue_time + lead_min.

        `history`: parsed observations of the corridor stations (any order; the neighbors
        feed the neighbor features). Observations after `issue_time` are ignored. Between
        trained leads (0/60/120/180 min) the max of the two bracketing leads is used.
        """
        return self._predict_many(history, [station_icao], issue_time, lead_min)[0]

    def _predict_many(
        self,
        history: Sequence[WxObs],
        stations: Sequence[str],
        issue_time: datetime,
        lead_min: float,
    ) -> list[Prediction]:
        if issue_time.tzinfo is None:
            raise WeatherModelError("issue_time must be tz-aware UTC")
        leads = self._bracket(lead_min)
        unknown = [s for s in stations if s not in self.stations]
        if unknown:
            raise WeatherModelError(f"stations not in the model: {unknown}")
        t = issue_time.timestamp()
        series = group_by_station(
            o for o in history if o.observed_at <= issue_time and o.station in self.stations
        )
        for s in stations:
            if series.get(s) is None or series[s].latest(t, _MAX_AGE_S) is None:
                raise WeatherModelError(f"{s}: no observation within METAR_MAX_AGE of {t}")
        cache: dict[str, dict[str, float]] = {}
        rows = [
            build_features(
                series,
                s,
                issue_time,
                lead,
                stations=self.stations,
                coords=self.coords,
                own_cache=cache,
            )
            for s in stations
            for lead in leads
        ]
        X = np.asarray(rows, dtype=np.float32)
        p_main = self.predict_matrix(X).reshape(len(stations), len(leads)).max(axis=1)
        cause_p = {
            k: self.predict_matrix(X, f"cause_{k}").reshape(len(stations), len(leads)).max(axis=1)
            for k in CAUSE_KEYS
        }
        out = []
        for i, s in enumerate(stations):
            probs: dict[Cause, float] = {CAUSE_KEYS[k]: float(v[i]) for k, v in cause_p.items()}
            # Ties resolve in CAUSE_KEYS order (thunderstorm first): deterministic.
            cause: Cause = max(probs, key=lambda c: probs[c])
            out.append(
                Prediction(
                    station=s,
                    issue_time=issue_time,
                    lead_min=float(lead_min),
                    p_below_limits=float(p_main[i]),
                    cause=cause,
                    cause_probs={str(c): v for c, v in probs.items()},
                    model_version=self.version,
                )
            )
        return out

    def predict_segment(
        self,
        history: Sequence[WxObs],
        stations: Sequence[str],
        issue_time: datetime,
        lead_min: float,
    ) -> SegmentPrediction:
        """Conservative segment value: MAX over its stations (any failing station raises)."""
        if not stations:
            raise WeatherModelError("segment has no stations")
        preds = self._predict_many(history, list(stations), issue_time, lead_min)
        worst = max(preds, key=lambda p: p.p_below_limits)  # first max wins: deterministic
        return SegmentPrediction(
            p_below_limits=worst.p_below_limits,
            cause=worst.cause,
            worst_station=worst.station,
            lead_min=float(lead_min),
            issue_time=issue_time,
            model_version=self.version,
            by_station=tuple(preds),
        )

    # ---------------------------------------------------------------- facts
    def prediction_fact(self, segment_id: str, pred: SegmentPrediction) -> Fact:
        """The briefing fact for a segment prediction. Every number in `text` is in values."""
        valid_at = pred.issue_time + timedelta(minutes=pred.lead_min)
        pct = round(pred.p_below_limits * 100)
        lead = round(pred.lead_min)
        cause_word = {
            "thunderstorm": "thunderstorm",
            "visibility": "low visibility",
            "ceiling": "low ceiling",
        }[pred.cause]
        return Fact(
            id=fact_ids.prediction(segment_id, valid_at),
            kind="prediction",
            text=(
                f"Weather model: {pct}% chance of below-limits weather ({cause_word}) on "
                f"{segment_id} in {lead} min, highest at {pred.worst_station}"
            ),
            values={
                "probability_pct": pct,
                "lead_min": lead,
                "cause": pred.cause,
                "station": pred.worst_station,
                "model_version": pred.model_version,
            },
            source=self.source,
            observed_at=pred.issue_time,
            raw_ref=None,
            sim=False,
        )
