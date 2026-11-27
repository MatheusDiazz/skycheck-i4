"""Learned trajectory model (#3) inference: nearest-pattern prediction 2-10 min ahead.

Artifact (written by `models/trajectory/train.py`): `trajectory-vN.meta.json` + `trajectory-vN.npz`.
The npz holds the training library: standardised history descriptors, the normalised future
continuations, and each continuation's pattern cluster (k-means over continuations, following
the trajectory-clustering idea). Prediction for a new track:

  1. Resample its recent fixes onto the 60 s grid, build the local frame + descriptor
     (`ml/trajectory_features.py`, identical to training).
  2. Find the K nearest training histories. The weighted majority pattern cluster among them
     is the predicted pattern; the position is the weighted mean continuation of the
     neighbours in that cluster (so a left and a right turn are never averaged into "straight").
  3. Uncertainty radius per horizon: the q-quantile of the distances from the prediction to ALL
     K neighbours' continuations (alternative patterns widen it), times a per-horizon scale
     calibrated on held-out validation windows to 90 % coverage, inflated when the query is far
     from anything in the library, with a floor. Radius always grows with the horizon.

Safety (AGENTS.md rules 1-3): this module decides nothing. `core/conflict.py` computes the
straight-line prediction too and uses the MORE CAUTIOUS of the two. On a missing/corrupt artifact
or too little history this raises (`TrajectoryModelError` / `NotEnoughHistory`) and the caller
uses dead reckoning only. It never returns a default prediction.

Pure (no network, no clock) and deterministic: ties in distance break on library index, ties in
the cluster vote on the lower cluster id.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from skycheck.contracts import PredictedPoint, TrackPoint
from skycheck.ml.trajectory_features import (
    DESCRIPTOR_NAMES,
    FEATURE_SET_VERSION,
    HIST_STEPS,
    STEP_S,
    Fix,
    descriptor,
    history_grid,
    make_frame,
    norm_to_latlon,
)

DEFAULT_ARTIFACT = Path(__file__).resolve().parents[4] / "models" / "artifacts" / "trajectory-v1"
MIN_POINTS = 3
MIN_SPAN_S = 60.0
HISTORY_LOOKBACK_S = (HIST_STEPS + 1) * STEP_S  # only fixes this recent are used (6 min)
INFERENCE_MAX_GAP_S = 300.0  # larger gaps inside the history: not enough (fresh) history
_ARRAYS = ("X", "fut_xy", "fut_dalt", "labels", "mean", "std", "weights", "radius_scale")


class TrajectoryModelError(RuntimeError):
    """No learned prediction available. The caller falls back to dead reckoning only."""


class NotEnoughHistory(TrajectoryModelError):  # noqa: N818 - reads better at call sites
    """The track has too few / too short / too gappy recent positions."""


@dataclass(frozen=True)
class NormPrediction:
    """Prediction in the normalised local frame (training/eval use this directly)."""

    xy: np.ndarray  # (H, 2) minutes-of-travel offsets (right, forward)
    dalt_ft: np.ndarray  # (H,)
    spread: np.ndarray  # (H,) neighbour spread, normalised units (before scale/floor)
    nn_dist: float  # distance to the nearest library history (standardised units)
    cluster: int


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_npz(path: Path, arrays: dict[str, np.ndarray]) -> None:
    """npz with fixed zip timestamps, so the same arrays give the same bytes."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(arrays):
            buf = io.BytesIO()
            np.lib.format.write_array(buf, np.ascontiguousarray(arrays[name]), allow_pickle=False)
            info = zipfile.ZipInfo(f"{name}.npy", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, buf.getvalue())


class PatternLibrary:
    """The nearest-pattern predictor over a library of (history, continuation) pairs."""

    def __init__(
        self,
        X: np.ndarray,
        fut_xy: np.ndarray,
        fut_dalt: np.ndarray,
        labels: np.ndarray,
        *,
        mean: np.ndarray,
        std: np.ndarray,
        weights: np.ndarray,
        k: int,
        spread_quantile: float,
        horizons_min: Sequence[int],
    ) -> None:
        self.X = np.asarray(X, dtype=np.float64)
        n_h = len(horizons_min)
        self.fut_xy = np.asarray(fut_xy, dtype=np.float64).reshape(len(self.X), n_h, 2)
        self.fut_dalt = np.asarray(fut_dalt, dtype=np.float64).reshape(len(self.X), n_h)
        self.labels = np.asarray(labels, dtype=np.int64)
        self.mean = np.asarray(mean, dtype=np.float64)
        self.std = np.asarray(std, dtype=np.float64)
        self.weights = np.asarray(weights, dtype=np.float64)
        self.k = int(min(k, len(self.X)))
        self.q = float(spread_quantile)
        self.horizons_min = tuple(int(h) for h in horizons_min)
        self._order = np.arange(len(self.X))

    def scale(self, raw: np.ndarray) -> np.ndarray:
        return (raw - self.mean) / self.std * self.weights

    def predict_norm(self, raw_desc: np.ndarray) -> NormPrediction:
        q = self.scale(np.asarray(raw_desc, dtype=np.float64))
        d = np.sqrt(np.sum((self.X - q) ** 2, axis=1))
        cand = np.argpartition(d, self.k - 1)[: self.k] if self.k < len(d) else self._order
        idx = cand[np.lexsort((cand, d[cand]))]  # by distance, then index (deterministic)
        dist = d[idx]
        w = 1.0 / (dist + 1e-3)
        labs = self.labels[idx]
        votes = np.bincount(labs, weights=w)
        cluster = int(np.argmax(votes))  # argmax returns the lowest id on ties
        sel = labs == cluster
        ws = w[sel] / w[sel].sum()
        xy = np.tensordot(ws, self.fut_xy[idx][sel], axes=1)  # (H, 2)
        dalt_nb = self.fut_dalt[idx][sel]
        dalt = np.zeros(len(self.horizons_min))
        for j in range(len(self.horizons_min)):
            col = dalt_nb[:, j]
            ok = np.isfinite(col)
            if ok.any():
                dalt[j] = float(np.median(col[ok]))
        err = np.linalg.norm(self.fut_xy[idx] - xy[None, :, :], axis=2)  # (K, H)
        spread = np.quantile(err, self.q, axis=0)
        return NormPrediction(xy, dalt, spread, float(dist[0]), cluster)


@dataclass(frozen=True)
class RadiusRule:
    scale: np.ndarray  # (H,) multiplier on the neighbour spread
    min_spread_per_min: float  # spread floor in normalised units per horizon minute
    floor_mi: float  # absolute floor
    nn_ref: float  # nn distance beyond which the radius is inflated proportionally

    def radius_mi(
        self, pred: NormPrediction, horizons_min: Sequence[int], norm: float
    ) -> np.ndarray:
        h = np.asarray(horizons_min, dtype=np.float64)
        spread = np.maximum(pred.spread, self.min_spread_per_min * h)
        inflate = max(1.0, pred.nn_dist / self.nn_ref) if self.nn_ref > 0 else 1.0
        r = self.scale * spread * norm * inflate
        r = np.maximum(r, self.floor_mi * h / h[0])
        return np.maximum.accumulate(r)  # never shrinks with horizon


def inference_grid(fixes: Sequence[Fix]) -> list[Fix]:
    """60 s grid ending at the newest fix. Raises NotEnoughHistory.

    Needs >= MIN_POINTS fixes spanning >= MIN_SPAN_S within HISTORY_LOOKBACK_S of the newest
    one, and no gap above INFERENCE_MAX_GAP_S. Grid times older than the first fix are
    extrapolated back at the first leg's constant velocity (a short history is allowed).
    """
    pts = sorted({f.t: f for f in fixes}.values(), key=lambda f: f.t)
    if not pts:
        raise NotEnoughHistory("no positions")
    t0 = pts[-1].t
    pts = [f for f in pts if f.t >= t0 - HISTORY_LOOKBACK_S]
    if len(pts) < MIN_POINTS or t0 - pts[0].t < MIN_SPAN_S:
        raise NotEnoughHistory(
            f"need >= {MIN_POINTS} positions over >= {MIN_SPAN_S:.0f} s "
            f"(have {len(pts)} over {t0 - pts[0].t:.0f} s)"
        )
    gaps = [b.t - a.t for a, b in zip(pts, pts[1:], strict=False)]
    if max(gaps) > INFERENCE_MAX_GAP_S:
        raise NotEnoughHistory(f"gap of {max(gaps):.0f} s in the recent history")
    first, second = pts[0], pts[1]
    ext: list[Fix] = []
    t_start = t0 - HIST_STEPS * STEP_S
    if t_start < first.t:
        dt = second.t - first.t
        vlat, vlon = (second.lat - first.lat) / dt, (second.lon - first.lon) / dt
        valt = None
        if first.alt_ft is not None and second.alt_ft is not None:
            valt = (second.alt_ft - first.alt_ft) / dt
        back = first.t - t_start
        alt = None if first.alt_ft is None or valt is None else first.alt_ft - valt * back
        if alt is None and first.alt_ft is not None:
            alt = first.alt_ft
        ext.append(Fix(t_start, first.lat - vlat * back, first.lon - vlon * back, alt))
    grid = history_grid([*ext, *pts], t0, max_gap_s=math.inf)
    if grid is None:  # pragma: no cover - the extension guarantees coverage
        raise NotEnoughHistory("could not resample the history")
    return grid


class TrajectoryModel:
    def __init__(self, meta: dict[str, Any], arrays: dict[str, np.ndarray]) -> None:
        self.meta = meta
        self.version = f"v{int(meta['version'])}"
        self.model_id = str(meta["model"])
        self.source = str(meta["source_label"])
        self.horizons_min: tuple[int, ...] = tuple(int(h) for h in meta["horizons_min"])
        self.entry_exit: list[tuple[float, float]] = [
            (float(p["lat"]), float(p["lon"])) for p in meta["entry_exit"]
        ]
        self.library = PatternLibrary(
            arrays["X"],
            arrays["fut_xy"],
            arrays["fut_dalt"],
            arrays["labels"],
            mean=arrays["mean"],
            std=arrays["std"],
            weights=arrays["weights"],
            k=int(meta["k"]),
            spread_quantile=float(meta["radius"]["spread_quantile"]),
            horizons_min=self.horizons_min,
        )
        r = meta["radius"]
        self.radius = RadiusRule(
            scale=np.asarray(arrays["radius_scale"], dtype=np.float64),
            min_spread_per_min=float(r["min_spread_per_min"]),
            floor_mi=float(r["floor_mi"]),
            nn_ref=float(r["nn_ref"]),
        )

    # ---------------------------------------------------------------- loading
    @classmethod
    def load(cls, path: str | Path = DEFAULT_ARTIFACT) -> TrajectoryModel:
        """Load from `.../trajectory-vN` (stem), its `.meta.json` or its `.npz`."""
        p = Path(path)
        name = p.name
        for suffix in (".meta.json", ".npz"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        meta_path = p.parent / f"{name}.meta.json"
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise TrajectoryModelError(
                f"trajectory model metadata missing or unreadable: {meta_path}"
            ) from exc
        if not isinstance(meta, dict):
            raise TrajectoryModelError(f"trajectory model metadata is not an object: {meta_path}")
        try:
            if int(meta["feature_set_version"]) != FEATURE_SET_VERSION:
                raise TrajectoryModelError(
                    f"artifact feature set v{meta['feature_set_version']} != code "
                    f"v{FEATURE_SET_VERSION}"
                )
            if list(meta["features"]) != list(DESCRIPTOR_NAMES):
                raise TrajectoryModelError("artifact feature list differs from the code's")
            info = meta["files"]["library"]
            npz_path = meta_path.parent / str(info["name"])
            if not npz_path.exists():
                raise TrajectoryModelError(f"trajectory model file missing: {npz_path}")
            if _sha256(npz_path) != info["sha256"]:
                raise TrajectoryModelError(f"trajectory model file corrupt (sha256): {npz_path}")
            with np.load(npz_path, allow_pickle=False) as z:
                arrays = {k: np.asarray(z[k]) for k in _ARRAYS}
            n, d = arrays["X"].shape
            n_h = len(meta["horizons_min"])
            if d != len(DESCRIPTOR_NAMES) or arrays["fut_xy"].shape != (n, 2 * n_h):
                raise TrajectoryModelError("trajectory model arrays have the wrong shape")
            if arrays["radius_scale"].shape != (n_h,) or n < 1:
                raise TrajectoryModelError("trajectory model radius table has the wrong shape")
            if not all(np.all(np.isfinite(arrays[k])) for k in _ARRAYS if k != "fut_dalt"):
                raise TrajectoryModelError("trajectory model arrays contain non-finite values")
            return cls(meta, arrays)
        except TrajectoryModelError:
            raise
        except Exception as exc:  # any decode/shape problem: no model, never a default
            raise TrajectoryModelError(f"trajectory model failed to load: {exc}") from exc

    # ---------------------------------------------------------------- inference
    def predict(
        self,
        track_points: Sequence[TrackPoint],
        horizons_min: Sequence[float] = (2, 4, 6, 8, 10),
    ) -> list[PredictedPoint]:
        """Predicted positions at newest-fix time + each horizon, with an uncertainty radius.

        Horizons must lie within the trained range (2-10 min). Between trained horizons the
        position is interpolated and the radius of the next trained horizon is used (cautious).
        Raises NotEnoughHistory / TrajectoryModelError; never returns a default.
        """
        lo, hi = self.horizons_min[0], self.horizons_min[-1]
        for h in horizons_min:
            if not (math.isfinite(h) and lo <= h <= hi):
                raise TrajectoryModelError(f"horizon {h} min outside the trained {lo}-{hi} min")
        fixes = []
        for p in track_points:
            if p.t.tzinfo is None:
                raise TrajectoryModelError("track point times must be tz-aware UTC")
            if not (math.isfinite(p.lat) and math.isfinite(p.lon)):
                continue
            alt = p.alt_ft if p.alt_ft is not None and math.isfinite(p.alt_ft) else None
            fixes.append(Fix(p.t.timestamp(), p.lat, p.lon, alt))
        grid = inference_grid(fixes)
        frame = make_frame(grid)
        pred = self.library.predict_norm(descriptor(grid, frame, self.entry_exit))
        radius = self.radius.radius_mi(pred, self.horizons_min, frame.norm_mi_per_min)
        trained = np.asarray(self.horizons_min, dtype=np.float64)
        t0 = datetime.fromtimestamp(frame.t0, tz=UTC)
        out: list[PredictedPoint] = []
        for h in horizons_min:
            x = float(np.interp(h, trained, pred.xy[:, 0]))
            y = float(np.interp(h, trained, pred.xy[:, 1]))
            lat, lon = norm_to_latlon(frame, x, y)
            j = int(np.searchsorted(trained, h, side="left"))
            alt = None
            if frame.alt0_ft is not None:
                alt = max(0.0, frame.alt0_ft + float(np.interp(h, trained, pred.dalt_ft)))
            out.append(
                PredictedPoint(
                    lat=lat,
                    lon=lon,
                    alt_ft=alt,
                    t=t0 + timedelta(minutes=float(h)),
                    radius_mi=float(radius[j]),
                )
            )
        return out
