"""Train the weather model (#1) and write the versioned artifact.

    uv run --project services/api python -m models.weather.train [--data PATH|gs://...]

Writes `models/artifacts/weather-v<N>.ubj` (P(below limits)), three small cause models
`weather-v<N>.cause-{ts,vis,ceiling}.ubj` and `weather-v<N>.meta.json` (features, splits,
threshold, data hash, file hashes, library versions). The test split is never read here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
from pathlib import Path
from typing import Any

import numpy as np
import xgboost as xgb

from models.weather.dataset import GCS_RAW, GRID, LEADS_H, SPLITS, load_all, manifest_sha256
from skycheck.core.thresholds import P_BELOW_RED, P_BELOW_YELLOW
from skycheck.ml.weather_features import (
    FEATURE_SET_VERSION,
    LOOKBACK,
    NEIGHBOR_RADIUS_KM,
    feature_names,
)

VERSION = 1
SEED = 42
NTHREAD = 4  # fixed so the trees are identical run to run
REPO_ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = REPO_ROOT / "models" / "artifacts"
GCS_MODELS = "gs://skycheck-i4-4311-skycheck/models/"

MAIN_PARAMS: dict[str, Any] = {
    "objective": "binary:logistic",
    "eval_metric": ["aucpr", "logloss"],  # the last one drives early stopping
    "tree_method": "hist",
    "max_depth": 6,
    "eta": 0.05,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "min_child_weight": 5,
    "lambda": 1.0,
    "seed": SEED,
    "nthread": NTHREAD,
}
CAUSE_PARAMS: dict[str, Any] = {**MAIN_PARAMS, "max_depth": 4, "eta": 0.1}
MAX_ROUNDS = 1500
EARLY_STOP = 100
CAUSES = ("ts", "vis", "ceiling")


def _fit(
    params: dict[str, Any], dtrain: xgb.DMatrix, dval: xgb.DMatrix, rounds: int
) -> xgb.Booster:
    return xgb.train(
        params,
        dtrain,
        num_boost_round=rounds,
        evals=[(dval, "val")],
        early_stopping_rounds=EARLY_STOP,
        verbose_eval=False,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _trim(b: xgb.Booster) -> xgb.Booster:
    """Keep only the trees up to the best (early-stopped) iteration."""
    best = int(b.best_iteration) + 1
    return b[:best]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default=None, help=f"IEM METAR CSV (local or {GCS_RAW})")
    ap.add_argument("--out", type=Path, default=ARTIFACTS)
    ap.add_argument("--no-cache", action="store_true")
    args = ap.parse_args(argv)

    random.seed(SEED)
    np.random.seed(SEED)
    hist, sets = load_all(args.data, use_cache=not args.no_cache)
    manifest = manifest_sha256()
    if manifest is not None and manifest != hist.sha256:
        print(f"WARNING: data sha256 {hist.sha256} != manifest {manifest}")
    names = feature_names(hist.stations)
    tr, va = sets["train"], sets["val"]
    print(f"train rows {len(tr.y):,} (pos {tr.y.mean():.3%}), val rows {len(va.y):,}")

    def dm(ds: Any, y: np.ndarray) -> xgb.DMatrix:
        return xgb.DMatrix(ds.X, label=y, feature_names=names, missing=np.nan, nthread=NTHREAD)

    main_b = _trim(_fit(MAIN_PARAMS, dm(tr, tr.y), dm(va, va.y), MAX_ROUNDS))
    cause_b = {
        c: _trim(
            _fit(
                CAUSE_PARAMS,
                dm(tr, getattr(tr, f"y_{c if c != 'ceiling' else 'ceil'}")),
                dm(va, getattr(va, f"y_{c if c != 'ceiling' else 'ceil'}")),
                600,
            )
        )
        for c in CAUSES
    }

    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"weather-v{VERSION}"
    files: dict[str, Path] = {"main": args.out / f"{stem}.ubj"}
    main_b.save_model(str(files["main"]))
    for c, b in cause_b.items():
        files[f"cause_{c}"] = args.out / f"{stem}.cause-{c}.ubj"
        b.save_model(str(files[f"cause_{c}"]))

    gain = main_b.get_score(importance_type="total_gain")
    top = sorted(gain.items(), key=lambda kv: -kv[1])[:15]
    meta = {
        "model": stem,
        "version": VERSION,
        "source_label": f"SkyCheck weather model v{VERSION}",
        "kind": "xgboost binary:logistic, one pooled model with lead_h as a feature",
        "label": "below limits at t+lead: vis < VIS_MIN or ceiling < CEIL_MIN or TS/VCTS "
        "(skycheck.core.thresholds); state = newest report <= t+lead within METAR_MAX_AGE; "
        "rows whose state is missing vis/sky are excluded",
        "leads_h": list(LEADS_H),
        "lead_interpolation": "between trained leads: max of the two bracketing leads",
        "grid_min": GRID.total_seconds() / 60,
        "lookback_h": LOOKBACK.total_seconds() / 3600,
        "neighbor_radius_km": NEIGHBOR_RADIUS_KM,
        "feature_set_version": FEATURE_SET_VERSION,
        "features": names,
        "stations": hist.stations,
        "station_coords": {k: list(v) for k, v in sorted(hist.coords.items())},
        "splits": {k: [a.date().isoformat(), b.date().isoformat()] for k, (a, b) in SPLITS.items()},
        "split_rule": "by target time, [start, end); test never used for any choice",
        "set_sizes": {k: int(len(v.y)) for k, v in sets.items() if k != "test"},
        "best_iteration": {"main": int(main_b.num_boosted_rounds())}
        | {c: int(b.num_boosted_rounds()) for c, b in cause_b.items()},
        "params": {"main": MAIN_PARAMS, "cause": CAUSE_PARAMS},
        "operating_threshold": {
            "value": P_BELOW_YELLOW.value,
            "source": P_BELOW_YELLOW.source,
            "name": "P_BELOW_YELLOW",
        },
        "red_threshold": {"value": P_BELOW_RED.value, "source": P_BELOW_RED.source},
        "cause": "argmax of three auxiliary classifiers (ts, vis, ceiling)",
        "data": {
            "file": "asos_metar_20241101_20261101.csv",
            "sha256": hist.sha256,
            "manifest_sha256": manifest,
            "rows": hist.n_rows,
            "parse_errors": hist.parse_errors,
            "first": hist.first.isoformat(),
            "last": hist.last.isoformat(),
            "gcs": GCS_RAW,
        },
        "files": {
            k: {"name": p.name, "sha256": _sha(p), "bytes": p.stat().st_size}
            for k, p in files.items()
        },
        "top_features_total_gain": [[k, round(v, 1)] for k, v in top],
        "versions": {
            "python": platform.python_version(),
            "xgboost": xgb.__version__,
            "numpy": np.__version__,
        },
        "seed": SEED,
        "gcs_path": GCS_MODELS + stem + "/",
    }
    meta_path = args.out / f"{stem}.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    total = sum(p.stat().st_size for p in files.values())
    print(f"wrote {meta_path} and {len(files)} model files ({total / 1e6:.2f} MB)")
    print("best rounds:", meta["best_iteration"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
