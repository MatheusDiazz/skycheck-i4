"""Train the learned trajectory model (#3) and write the versioned artifact.

    uv run --project services/api python -m models.trajectory.train [--local-recordings PATH]

Steps (the test split is never read here):
  1. Windows from the time splits in `dataset.py` (fit / val; train = fit + val).
  2. Cluster the normalised 2-10 min continuations of the fit windows with k-means (seeded):
     the trajectory patterns.
  3. Model selection on val: K neighbours x number of clusters, by mean median error.
  4. Radius calibration on val (split-conformal style): nn_ref = 95th pct nearest-neighbour
     distance; per-horizon scale = 90th pct of error / (spread * speed * inflation).
     The dead-reckoning baseline radius is calibrated on the same val windows.
  5. Refit the clusters + library on train (fit + val) with the chosen settings, keep the
     val-calibrated radius scales, and write models/artifacts/trajectory-v<N>.{npz,meta.json}.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
from pathlib import Path
from typing import Any

import numpy as np
import sklearn
from sklearn.cluster import KMeans

from models.trajectory.baseline import calibrate_dr_scale
from models.trajectory.dataset import (
    DEMO_DATES,
    DEMO_ROOT,
    LOCAL_ROOT_DEFAULT,
    LOCAL_UNTIL,
    SPLITS,
    demo_tracks,
    local_tracks,
    split_windows,
)
from models.trajectory.metrics import (
    evaluate_windows,
    learned_errors,
    learned_preds,
)
from models.trajectory.tracks import (
    REPO_ROOT,
    Window,
    files_sha256,
    load_entry_exit,
    snapshot_keys,
    utc,
)
from skycheck.ml.trajectory_features import (
    DESCRIPTOR_GROUPS,
    DESCRIPTOR_NAMES,
    FEATURE_SET_VERSION,
    HORIZONS_MIN,
)
from skycheck.ml.trajectory_model import PatternLibrary, RadiusRule, save_npz

VERSION = 1
SEED = 42
ARTIFACTS = REPO_ROOT / "models" / "artifacts"
GROUP_WEIGHTS = {"hist": 1.0, "speed": 1.0, "vrate": 0.5, "alt": 1.0, "ee": 0.7}
K_GRID = (16, 32, 64)
CLUSTER_GRID = (8, 16, 24)
SPREAD_QUANTILE = 0.9
TARGET_COVERAGE = 0.9
MIN_SPREAD_PER_MIN = 0.03  # normalised units per horizon minute (3 % of distance flown)
FLOOR_MI = 0.1  # at the first horizon, scaled linearly with horizon


def _stack(windows: list[Window]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    X = np.stack([w.desc for w in windows])
    F = np.stack([w.fut_xy for w in windows])
    A = np.stack([w.fut_dalt for w in windows])
    return X, F, A


def fit_library(
    windows: list[Window], k: int, n_clusters: int
) -> tuple[PatternLibrary, dict[str, np.ndarray]]:
    X, F, A = _stack(windows)
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-9] = 1.0
    weights = np.asarray([GROUP_WEIGHTS[g] for g in DESCRIPTOR_GROUPS])
    km = KMeans(n_clusters=n_clusters, random_state=SEED, n_init=10).fit(F)
    labels = km.labels_.astype(np.int64)
    Xs = (X - mean) / std * weights
    lib = PatternLibrary(
        Xs,
        F,
        A,
        labels,
        mean=mean,
        std=std,
        weights=weights,
        k=k,
        spread_quantile=SPREAD_QUANTILE,
        horizons_min=HORIZONS_MIN,
    )
    arrays = {
        "X": Xs.astype(np.float64),
        "fut_xy": F.astype(np.float64),
        "fut_dalt": A.astype(np.float64),
        "labels": labels,
        "mean": mean,
        "std": std,
        "weights": weights,
        "centroids": np.round(km.cluster_centers_, 9),  # OpenMP sums differ at 1e-15
    }
    return lib, arrays


def calibrate_radius(lib: PatternLibrary, val: list[Window]) -> RadiusRule:
    preds = learned_preds(lib, val)
    err = learned_errors(preds, val)
    nn_ref = float(np.quantile([p.nn_dist for p in preds], 0.95))
    base = RadiusRule(np.ones(len(HORIZONS_MIN)), MIN_SPREAD_PER_MIN, 0.0, nn_ref)
    # radius with scale 1 and no floor, then the scale that covers TARGET_COVERAGE of val
    unit = np.asarray(
        [
            base.radius_mi(p, HORIZONS_MIN, w.norm_mi_per_min)
            for p, w in zip(preds, val, strict=True)
        ]
    )
    # per-horizon scale; RadiusRule.radius_mi applies a running max, so radii still grow
    scale = np.quantile(err / unit, TARGET_COVERAGE, axis=0)
    return RadiusRule(scale, MIN_SPREAD_PER_MIN, FLOOR_MI, nn_ref)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--local-recordings",
        type=Path,
        default=LOCAL_ROOT_DEFAULT,
        help="local recorder root (optional; skipped if missing)",
    )
    ap.add_argument("--no-local", action="store_true", help="train on the demo pack only")
    args = ap.parse_args(argv)

    entry = load_entry_exit()
    ee = [(lat, lon) for _, lat, lon in entry]
    demo = demo_tracks()
    local_root = None if args.no_local else args.local_recordings
    local = local_tracks(local_root)
    ws = split_windows(demo, local, ee, ("fit", "val"))
    fit, val = ws["fit"], ws["val"]
    n_local = sum(1 for w in fit if w.source == "local")
    print(f"windows: fit={len(fit)} (local {n_local}) val={len(val)}")

    # ---- model selection on val
    selection: list[dict[str, Any]] = []
    for n_cl in CLUSTER_GRID:
        for k in K_GRID:
            lib, _ = fit_library(fit, k, n_cl)
            err = learned_errors(learned_preds(lib, val), val)
            score = float(np.mean(np.median(err, axis=0)))
            selection.append({"k": k, "n_clusters": n_cl, "val_mean_median_error_mi": score})
            print(f"  k={k:3d} clusters={n_cl:2d} val mean median err={score:.3f} mi")
    best = min(
        selection,
        key=lambda r: (r["val_mean_median_error_mi"], r["k"], r["n_clusters"]),
    )
    k, n_cl = int(best["k"]), int(best["n_clusters"])

    lib_fit, _ = fit_library(fit, k, n_cl)
    rule = calibrate_radius(lib_fit, val)
    dr_scale = calibrate_dr_scale(val, HORIZONS_MIN, TARGET_COVERAGE)
    val_metrics = evaluate_windows(lib_fit, rule, dr_scale, val, HORIZONS_MIN)

    # ---- refit on train = fit + val
    train = fit + val
    _, arrays = fit_library(train, k, n_cl)
    arrays["radius_scale"] = rule.scale
    arrays["dr_scale"] = dr_scale
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    stem = f"trajectory-v{VERSION}"
    npz = ARTIFACTS / f"{stem}.npz"
    save_npz(npz, arrays)

    data_hash = hashlib.sha256()
    data_hash.update(files_sha256(DEMO_ROOT, DEMO_DATES).encode())
    if local:
        assert local_root is not None
        data_hash.update(files_sha256(local_root, until=LOCAL_UNTIL).encode())
    meta: dict[str, Any] = {
        "model": stem,
        "version": VERSION,
        "source_label": f"SkyCheck trajectory model v{VERSION}",
        "kind": "nearest-pattern (k-NN over history descriptors, k-means continuation patterns)",
        "feature_set_version": FEATURE_SET_VERSION,
        "features": list(DESCRIPTOR_NAMES),
        "feature_groups": list(DESCRIPTOR_GROUPS),
        "group_weights": GROUP_WEIGHTS,
        "horizons_min": list(HORIZONS_MIN),
        "k": k,
        "n_clusters": n_cl,
        "seed": SEED,
        "radius": {
            "spread_quantile": SPREAD_QUANTILE,
            "target_coverage": TARGET_COVERAGE,
            "calibrated_on": "val",
            "scale": [float(x) for x in rule.scale],
            "min_spread_per_min": MIN_SPREAD_PER_MIN,
            "floor_mi": FLOOR_MI,
            "nn_ref": rule.nn_ref,
        },
        "dead_reckoning_radius_scale_min": [float(x) for x in dr_scale],
        "entry_exit": [{"ident": i, "lat": lat, "lon": lon} for i, lat, lon in entry],
        "splits": {
            name: {"start": utc(lo), "end_exclusive": utc(hi)} for name, (lo, hi) in SPLITS.items()
        },
        "local_recordings_used": bool(local),
        "local_recordings_until": LOCAL_UNTIL.isoformat(),
        "local_snapshots": len(snapshot_keys(local_root, until=LOCAL_UNTIL))
        if local_root and local
        else 0,
        "set_sizes": {
            "fit": len(fit),
            "fit_local": n_local,
            "val": len(val),
            "train": len(train),
        },
        "model_selection_on_val": selection,
        "val_metrics": val_metrics,
        "data_sha256": data_hash.hexdigest(),
        "files": {
            "library": {
                "name": npz.name,
                "sha256": hashlib.sha256(npz.read_bytes()).hexdigest(),
                "bytes": npz.stat().st_size,
            }
        },
        "libraries": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "scikit-learn": sklearn.__version__,
        },
    }
    (ARTIFACTS / f"{stem}.meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(f"chosen k={k} clusters={n_cl}; wrote {npz} ({npz.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
