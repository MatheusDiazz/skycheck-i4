"""PRIVATE dead-reckoning baseline for evaluation only (the real one lives in core/conflict.py).

Constant velocity from the last minute of positions (the same information TrackPoint carries;
no reported velocity/track is used). Its radius is speed-proportional: r_h = c_h * v, with c_h the
90th percentile of error / speed on the validation windows, i.e. calibrated exactly like the
learned model's radius, so the coverage comparison is fair.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from models.trajectory.tracks import Window
from skycheck.ml.trajectory_features import from_local, to_local


def dr_positions(w: Window, horizons_min: Sequence[int]) -> list[tuple[float, float]]:
    ve, vn = w.dr_vel_en_mi_per_min
    return [from_local(ve * h, vn * h, w.lat0, w.lon0) for h in horizons_min]


def errors_mi(
    pred: Sequence[tuple[float, float]], truth: Sequence[tuple[float, float]]
) -> np.ndarray:
    out = []
    for (plat, plon), (tlat, tlon) in zip(pred, truth, strict=True):
        e, n = to_local(tlat, tlon, plat, plon)
        out.append(float(np.hypot(e, n)))
    return np.asarray(out)


def dr_errors(windows: Sequence[Window], horizons_min: Sequence[int]) -> np.ndarray:
    """(N, H) dead-reckoning position errors in miles."""
    return np.asarray([errors_mi(dr_positions(w, horizons_min), w.truth_latlon) for w in windows])


def calibrate_dr_scale(
    windows: Sequence[Window], horizons_min: Sequence[int], q: float
) -> np.ndarray:
    err = dr_errors(windows, horizons_min)
    norm = np.asarray([w.norm_mi_per_min for w in windows])[:, None]
    return np.quantile(err / norm, q, axis=0)
