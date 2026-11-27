"""Evaluate the trajectory model (#3) on the held-out test blocks.

    uv run --project services/api python -m models.trajectory.evaluate

Loads the shipped artifact through `skycheck.ml.trajectory_model.TrajectoryModel` (no refit,
no choice made here), rebuilds the test windows from the demo-day pack and writes
`evals/results/traffic_model.json`: per horizon, median / 90th pct position error, radius
coverage for the learned model, the dead-reckoning baseline and the cautious union, plus the
subset that matters for air taxis (below 5,000 ft within 10 mi of a corridor entry/exit point),
and the latency of the full `predict()` path on real TrackPoints.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from models.trajectory.dataset import SPLITS, demo_tracks, split_windows
from models.trajectory.metrics import evaluate_windows
from models.trajectory.tracks import REPO_ROOT, Track, Window, utc
from skycheck.contracts import TrackPoint
from skycheck.ml.trajectory_model import DEFAULT_ARTIFACT, TrajectoryModel

OUT = REPO_ROOT / "evals" / "results" / "traffic_model.json"
NEAR_EE_MI = 10.0
LOW_ALT_FT = 5000.0
LATENCY_SAMPLE = 500


def _latency_ms(
    model: TrajectoryModel, tracks: list[Track], windows: list[Window]
) -> dict[str, float]:
    """Time the full predict() on the raw fixes up to each sampled window's t0."""
    by = {t.icao24: [] for t in tracks}
    for t in tracks:
        by[t.icao24].append(t)
    sample = windows[:: max(1, len(windows) // LATENCY_SAMPLE)][:LATENCY_SAMPLE]
    times = []
    for w in sample:
        tr = next(t for t in by[w.icao24] if t.fixes[0].t <= w.t0 <= t.fixes[-1].t)
        pts = [
            TrackPoint(
                lat=f.lat,
                lon=f.lon,
                alt_ft=f.alt_ft,
                t=datetime.fromtimestamp(f.t, tz=UTC),
            )
            for f in tr.fixes
            if w.t0 - 900 <= f.t <= w.t0
        ]
        t = time.perf_counter()
        model.predict(pts)
        times.append((time.perf_counter() - t) * 1000)
    return {
        "n": len(times),
        "median_ms": float(np.median(times)),
        "p99_ms": float(np.quantile(times, 0.99)),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artifact", type=Path, default=DEFAULT_ARTIFACT)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)

    model = TrajectoryModel.load(args.artifact)
    meta = model.meta
    horizons = model.horizons_min
    lib, rule = model.library, model.radius
    with np.load(Path(args.artifact).parent / meta["files"]["library"]["name"]) as z:
        dr_scale = np.asarray(z["dr_scale"])

    demo = demo_tracks()
    ws = split_windows(demo, [], model.entry_exit, ("test", "test_night"))
    blocks: dict[str, Any] = {}
    for name in ("test", "test_night"):
        w = ws[name]
        sub = [x for x in w if x.ee_dist_mi <= NEAR_EE_MI and (x.alt0_ft or 0) <= LOW_ALT_FT]
        lo, hi = SPLITS[name]
        blocks[name] = {
            "range": {"start": utc(lo), "end_exclusive": utc(hi)},
            "windows": len(w),
            "aircraft": len({x.icao24 for x in w}),
            "metrics": evaluate_windows(lib, rule, dr_scale, w, horizons) if w else None,
            "near_entry_exit_low": {
                "filter": f"alt <= {LOW_ALT_FT:.0f} ft and <= {NEAR_EE_MI:.0f} mi "
                "from an entry/exit point",
                "windows": len(sub),
                "metrics": evaluate_windows(lib, rule, dr_scale, sub, horizons) if sub else None,
            },
        }
    result: dict[str, Any] = {
        "model": meta["model"],
        "source_label": meta["source_label"],
        "data_sha256": meta["data_sha256"],
        "artifact_sha256": meta["files"]["library"]["sha256"],
        "horizons_min": list(horizons),
        "train_ranges": {
            "fit": meta["splits"]["fit"],
            "val": meta["splits"]["val"],
            "local_recordings_used": meta["local_recordings_used"],
        },
        "set_sizes": {
            **meta["set_sizes"],
            **{k: v["windows"] for k, v in blocks.items()},
        },
        "chosen": {
            "k": meta["k"],
            "n_clusters": meta["n_clusters"],
            "radius": meta["radius"],
        },
        "baseline": "dead reckoning: constant velocity from the last minute of positions; radius "
        "= speed x per-horizon factor calibrated on val to 90% coverage (same as learned)",
        "cautious_union_note": "conflict checks keep BOTH circles; coverage = truth inside either",
        "test": blocks["test"],
        "test_night": blocks["test_night"],
        "predict_latency": _latency_ms(model, demo, ws["test"]),
        "notes": [
            "Test windows were never used for any choice "
            "(K, clusters and radius scales come from val).",
            "Windows are 60 s apart and overlap, so they are not independent samples.",
            "Errors are large at 8-10 min because much low-level traffic is maneuvering "
            "(pattern work, training, circling); both methods' radii are correspondingly wide.",
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: result[k] for k in ("set_sizes", "predict_latency")}, indent=2))
    for name in ("test", "test_night"):
        m = blocks[name]["metrics"]
        if not m:
            continue
        print(f"{name}: h  learned med/p90/cov | DR med/p90/cov | union cov")
        for h, v in m.items():
            lv, dv = v["learned"], v["dead_reckoning"]
            lm = f"{lv['median_error_mi']:.2f}/{lv['p90_error_mi']:.2f}/{lv['coverage']:.3f}"
            print(
                f"  {h:>5} {lm}"
                f" | {dv['median_error_mi']:.2f}/{dv['p90_error_mi']:.2f}/{dv['coverage']:.3f}"
                f" | {v['cautious_union']['coverage']:.3f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
