"""Shared prediction + metrics for training (validation) and evaluation (test).

Uses the SAME PatternLibrary / RadiusRule code as `skycheck/ml/trajectory_model.py`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np

from models.trajectory.baseline import dr_errors, errors_mi
from models.trajectory.tracks import Window
from skycheck.ml.trajectory_features import Frame, norm_to_latlon
from skycheck.ml.trajectory_model import NormPrediction, PatternLibrary, RadiusRule


def frame_of(w: Window) -> Frame:
    return Frame(
        w.lat0,
        w.lon0,
        w.heading_deg,
        w.norm_mi_per_min * 60.0,
        w.norm_mi_per_min,
        w.alt0_ft,
        w.t0,
    )


def learned_preds(lib: PatternLibrary, windows: Sequence[Window]) -> list[NormPrediction]:
    return [lib.predict_norm(w.desc) for w in windows]


def learned_errors(preds: Sequence[NormPrediction], windows: Sequence[Window]) -> np.ndarray:
    """(N, H) learned-model position errors in miles."""
    out = []
    for p, w in zip(preds, windows, strict=True):
        f = frame_of(w)
        pts = [norm_to_latlon(f, float(x), float(y)) for x, y in p.xy]
        out.append(errors_mi(pts, w.truth_latlon))
    return np.asarray(out)


def learned_radii(
    rule: RadiusRule,
    preds: Sequence[NormPrediction],
    windows: Sequence[Window],
    horizons: Sequence[int],
) -> np.ndarray:
    return np.asarray(
        [
            rule.radius_mi(p, horizons, w.norm_mi_per_min)
            for p, w in zip(preds, windows, strict=True)
        ]
    )


def dr_radii(scale: np.ndarray, windows: Sequence[Window]) -> np.ndarray:
    norm = np.asarray([w.norm_mi_per_min for w in windows])[:, None]
    return scale[None, :] * norm


def summarize(
    horizons: Sequence[int],
    err_l: np.ndarray,
    rad_l: np.ndarray,
    err_d: np.ndarray,
    rad_d: np.ndarray,
) -> dict[str, Any]:
    """Per-horizon metrics for learned, dead reckoning and the cautious combination.

    cautious_union = both circles are kept (what conflict.py does when it takes the more
    cautious of the two): the truth counts as covered when it is inside EITHER circle. A single
    point error is not meaningful for a union, so we report its coverage and the radius of the
    larger circle.
    """
    out: dict[str, Any] = {}
    for j, h in enumerate(horizons):
        cov_l = err_l[:, j] <= rad_l[:, j]
        cov_d = err_d[:, j] <= rad_d[:, j]
        out[f"{h}min"] = {
            "learned": {
                "median_error_mi": float(np.median(err_l[:, j])),
                "p90_error_mi": float(np.quantile(err_l[:, j], 0.9)),
                "coverage": float(cov_l.mean()),
                "median_radius_mi": float(np.median(rad_l[:, j])),
            },
            "dead_reckoning": {
                "median_error_mi": float(np.median(err_d[:, j])),
                "p90_error_mi": float(np.quantile(err_d[:, j], 0.9)),
                "coverage": float(cov_d.mean()),
                "median_radius_mi": float(np.median(rad_d[:, j])),
            },
            "cautious_union": {
                "coverage": float((cov_l | cov_d).mean()),
                "median_max_radius_mi": float(np.median(np.maximum(rad_l[:, j], rad_d[:, j]))),
            },
        }
    return out


def evaluate_windows(
    lib: PatternLibrary,
    rule: RadiusRule,
    dr_scale: np.ndarray,
    windows: Sequence[Window],
    horizons: Sequence[int],
) -> dict[str, Any]:
    preds = learned_preds(lib, windows)
    el = learned_errors(preds, windows)
    rl = learned_radii(rule, preds, windows, horizons)
    ed = dr_errors(windows, horizons)
    rd = dr_radii(dr_scale, windows)
    return summarize(horizons, el, rl, ed, rd)
