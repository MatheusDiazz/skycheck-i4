"""Trajectory model (#3) inference: determinism, radii, loading failures, history checks.

Uses a tiny synthetic artifact written in tmp_path (fast, independent of the shipped one),
plus a smoke test of the shipped artifact when it is present.
"""

from __future__ import annotations

import json
import math
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from skycheck.contracts import TrackPoint
from skycheck.ml.trajectory_features import (
    DESCRIPTOR_GROUPS,
    DESCRIPTOR_NAMES,
    FEATURE_SET_VERSION,
    HORIZONS_MIN,
    Fix,
    descriptor,
    history_grid,
    local_norm,
    make_frame,
    norm_to_latlon,
)
from skycheck.ml.trajectory_model import (
    DEFAULT_ARTIFACT,
    NotEnoughHistory,
    TrajectoryModel,
    TrajectoryModelError,
    save_npz,
)

T0 = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
EE = [(28.127826, -81.810639)]


def _straight(
    n: int = 8,
    step_s: float = 30.0,
    heading: float = 90.0,
    mph: float = 120.0,
    alt: float | None = 1500.0,
    turn_deg_per_min: float = 0.0,
) -> list[TrackPoint]:
    pts = []
    lat, lon, h = 28.10, -81.90, heading
    for i in range(n):
        pts.append(TrackPoint(lat=lat, lon=lon, alt_ft=alt, t=T0 + timedelta(seconds=i * step_s)))
        d = mph / 3600 * step_s
        lat += d * math.cos(math.radians(h)) / 69.09
        lon += d * math.sin(math.radians(h)) / (69.09 * math.cos(math.radians(lat)))
        h += turn_deg_per_min * step_s / 60
    return pts


def _write_artifact(dirpath: Path, n: int = 200, seed: int = 1) -> Path:
    """A synthetic library: straight-ahead continuations with noise, two clusters."""
    rng = np.random.default_rng(seed)
    d = len(DESCRIPTOR_NAMES)
    n_h = len(HORIZONS_MIN)
    X = rng.normal(size=(n, d))
    h = np.asarray(HORIZONS_MIN, dtype=float)
    fut = np.zeros((n, n_h, 2))
    fut[:, :, 1] = h
    fut[:, :, 0] = rng.normal(scale=0.1, size=(n, 1)) * h
    labels = (fut[:, -1, 0] > 0).astype(np.int64)
    arrays = {
        "X": X,
        "fut_xy": fut.reshape(n, 2 * n_h),
        "fut_dalt": np.zeros((n, n_h)),
        "labels": labels,
        "mean": np.zeros(d),
        "std": np.ones(d),
        "weights": np.ones(d),
        "radius_scale": np.full(n_h, 1.2),
        "dr_scale": h,
    }
    npz = dirpath / "trajectory-v9.npz"
    save_npz(npz, arrays)
    import hashlib

    meta = {
        "model": "trajectory-v9",
        "version": 9,
        "source_label": "SkyCheck trajectory model v9",
        "feature_set_version": FEATURE_SET_VERSION,
        "features": list(DESCRIPTOR_NAMES),
        "feature_groups": list(DESCRIPTOR_GROUPS),
        "horizons_min": list(HORIZONS_MIN),
        "k": 16,
        "radius": {
            "spread_quantile": 0.9,
            "min_spread_per_min": 0.03,
            "floor_mi": 0.1,
            "nn_ref": 3.0,
        },
        "entry_exit": [{"ident": "STX", "lat": EE[0][0], "lon": EE[0][1]}],
        "files": {
            "library": {"name": npz.name, "sha256": hashlib.sha256(npz.read_bytes()).hexdigest()}
        },
    }
    (dirpath / "trajectory-v9.meta.json").write_text(json.dumps(meta))
    return dirpath / "trajectory-v9"


@pytest.fixture()
def model(tmp_path: Path) -> TrajectoryModel:
    return TrajectoryModel.load(_write_artifact(tmp_path))


def test_load_by_stem_meta_or_npz(tmp_path: Path) -> None:
    stem = _write_artifact(tmp_path)
    for p in (stem, Path(f"{stem}.meta.json"), Path(f"{stem}.npz")):
        assert TrajectoryModel.load(p).version == "v9"


def test_missing_artifact_raises(tmp_path: Path) -> None:
    with pytest.raises(TrajectoryModelError, match="missing"):
        TrajectoryModel.load(tmp_path / "trajectory-v1")


def test_missing_npz_raises(tmp_path: Path) -> None:
    stem = _write_artifact(tmp_path)
    Path(f"{stem}.npz").unlink()
    with pytest.raises(TrajectoryModelError, match="missing"):
        TrajectoryModel.load(stem)


def test_corrupt_npz_raises(tmp_path: Path) -> None:
    stem = _write_artifact(tmp_path)
    p = Path(f"{stem}.npz")
    p.write_bytes(p.read_bytes()[:-10] + b"0123456789")
    with pytest.raises(TrajectoryModelError, match="corrupt"):
        TrajectoryModel.load(stem)


def test_feature_mismatch_raises(tmp_path: Path) -> None:
    stem = _write_artifact(tmp_path)
    mp = Path(f"{stem}.meta.json")
    meta = json.loads(mp.read_text())
    meta["features"] = meta["features"][:-1]
    mp.write_text(json.dumps(meta))
    with pytest.raises(TrajectoryModelError, match="feature list"):
        TrajectoryModel.load(stem)


def test_deterministic(model: TrajectoryModel, tmp_path: Path) -> None:
    pts = _straight(turn_deg_per_min=10)
    a = model.predict(pts)
    b = model.predict(list(reversed(pts)))  # input order does not matter
    other = tmp_path / "again"
    other.mkdir()
    c = TrajectoryModel.load(_write_artifact(other)).predict(pts)
    assert a == b == c


def test_radius_positive_and_grows(model: TrajectoryModel) -> None:
    out = model.predict(_straight())
    radii = [p.radius_mi for p in out]
    assert all(r > 0 for r in radii)
    assert radii == sorted(radii)
    assert radii[-1] > radii[0]


def test_times_and_straight_line(model: TrajectoryModel) -> None:
    pts = _straight(heading=90.0, mph=120.0)
    out = model.predict(pts)
    assert [p.t for p in out] == [pts[-1].t + timedelta(minutes=h) for h in HORIZONS_MIN]
    # library continuations are ~straight ahead: 10 min at 120 mph = ~20 mi east
    last = out[-1]
    assert last.lon > pts[-1].lon
    assert abs(last.lat - pts[-1].lat) < 0.1
    assert last.alt_ft == pytest.approx(1500.0)


def test_unknown_altitude_gives_none(model: TrajectoryModel) -> None:
    out = model.predict(_straight(alt=None))
    assert all(p.alt_ft is None for p in out)


def test_intermediate_horizon_uses_next_radius(model: TrajectoryModel) -> None:
    out = model.predict(_straight(), horizons_min=(2, 3, 4))
    assert out[1].radius_mi == out[2].radius_mi


@pytest.mark.parametrize("h", [1, 11, float("nan")])
def test_horizon_outside_trained_range(model: TrajectoryModel, h: float) -> None:
    with pytest.raises(TrajectoryModelError, match="horizon"):
        model.predict(_straight(), horizons_min=(h,))


def test_not_enough_points(model: TrajectoryModel) -> None:
    with pytest.raises(NotEnoughHistory):
        model.predict(_straight(n=2))
    with pytest.raises(NotEnoughHistory):
        model.predict([])


def test_not_enough_span(model: TrajectoryModel) -> None:
    with pytest.raises(NotEnoughHistory, match="60"):
        model.predict(_straight(n=4, step_s=15))  # 45 s


def test_minimum_history_is_enough(model: TrajectoryModel) -> None:
    assert len(model.predict(_straight(n=3, step_s=30))) == 5  # 3 points over 60 s


def test_gap_in_history_rejected(model: TrajectoryModel) -> None:
    pts = _straight(n=8, step_s=30)
    gappy = [pts[0], *[p.model_copy(update={"t": p.t + timedelta(minutes=5)}) for p in pts[1:3]]]
    with pytest.raises(NotEnoughHistory, match="gap"):
        model.predict(gappy)


def test_naive_time_rejected(model: TrajectoryModel) -> None:
    pts = [p.model_copy(update={"t": p.t.replace(tzinfo=None)}) for p in _straight()]
    with pytest.raises(TrajectoryModelError, match="tz-aware"):
        model.predict(pts)


def test_frame_round_trip() -> None:
    fixes = [Fix(i * 60.0, 28.0 + i * 0.01, -81.5 + i * 0.012, 1000.0) for i in range(6)]
    grid = history_grid(fixes, 300.0, max_gap_s=90)
    assert grid is not None
    frame = make_frame(grid)
    x, y = local_norm(frame, 28.2, -81.3)
    lat, lon = norm_to_latlon(frame, x, y)
    assert (lat, lon) == pytest.approx((28.2, -81.3), abs=1e-9)
    # straight constant-speed history lies on the negative y axis, 1 unit per minute
    desc = descriptor(grid, frame, EE)
    assert desc[0] == pytest.approx(0.0, abs=1e-3)
    assert desc[1] == pytest.approx(-1.0, rel=1e-3)


def test_history_grid_rejects_gap() -> None:
    fixes = [Fix(0.0, 28.0, -81.0, None), Fix(400.0, 28.1, -81.0, None)]
    assert history_grid(fixes, 400.0, max_gap_s=150) is None


@pytest.mark.skipif(
    not Path(f"{DEFAULT_ARTIFACT}.meta.json").exists(), reason="shipped artifact not built"
)
def test_shipped_artifact_predicts_fast(tmp_path: Path) -> None:
    import time

    m = TrajectoryModel.load()
    pts = _straight(n=11, step_s=30, turn_deg_per_min=3)
    m.predict(pts)
    t = time.perf_counter()
    for _ in range(20):
        out = m.predict(pts)
    assert (time.perf_counter() - t) / 20 < 0.005
    assert all(p.radius_mi > 0 for p in out)
    # a copy elsewhere loads too (paths in the metadata are relative)
    for suffix in (".meta.json", ".npz"):
        shutil.copy(f"{DEFAULT_ARTIFACT}{suffix}", tmp_path / f"trajectory-v1{suffix}")
    assert TrajectoryModel.load(tmp_path / "trajectory-v1").predict(pts) == out
