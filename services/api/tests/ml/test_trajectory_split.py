"""Trajectory data prep: stitching, windows and the time split (no leakage)."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from models.trajectory.dataset import SPLITS
from models.trajectory.tracks import build_tracks, make_windows

from skycheck.ml.trajectory_features import HIST_STEPS, HORIZONS_MIN, STEP_S

T0 = datetime(2026, 6, 18, 16, 0, tzinfo=UTC)
EE = [(28.127826, -81.810639)]


def _state(icao: str, t: int, lat: float, lon: float, on_ground: bool = False) -> list[object]:
    return [
        icao,
        "N1",
        "US",
        t,
        t,
        lon,
        lat,
        457.2,
        on_ground,
        50.0,
        90.0,
        0.0,
        None,
        None,
        "1200",
        False,
        0,
    ]


def _write_recordings(root: Path, minutes: int = 90) -> None:
    for i in range(minutes):
        at = T0 + timedelta(minutes=i)
        t = int(at.timestamp())
        states = [_state("abc123", t, 28.1, -82.0 + 0.03 * i)]
        if i in (40, 41):  # a landing in the middle of a second aircraft's track
            states.append(_state("def456", t, 28.3, -81.5, on_ground=True))
        else:
            states.append(_state("def456", t, 28.3 + 0.02 * i, -81.5))
        if i == 50:  # an impossible jump is dropped
            states.append(_state("bad999", t, 10.0, 10.0))
        payload = json.dumps({"time": t, "states": states})
        raw = {
            "feed": "traffic",
            "url": "test",
            "fetched_at": at.isoformat(),
            "ok": True,
            "http_status": 200,
            "error": None,
            "content_type": "application/json",
            "payload": payload,
        }
        d = root / f"{at:%Y-%m-%d}" / "traffic"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{at:%H%M%S}Z.json.gz").write_bytes(gzip.compress(json.dumps(raw).encode(), mtime=0))


def test_tracks_stitch_and_split_on_ground(tmp_path: Path) -> None:
    _write_recordings(tmp_path)
    tracks = build_tracks(tmp_path, "t")
    by = {}
    for tr in tracks:
        by.setdefault(tr.icao24, []).append(tr)
    assert len(by["abc123"]) == 1 and len(by["abc123"][0].fixes) == 90
    assert len(by["def456"]) == 2  # cut at the on_ground fixes
    assert "bad999" not in by  # single fix: not a track
    assert by["abc123"][0].fixes[0].alt_ft == pytest.approx(1500.0)


def test_windows_never_cross_split_boundary(tmp_path: Path) -> None:
    _write_recordings(tmp_path)
    tracks = build_tracks(tmp_path, "t")
    boundary = (T0 + timedelta(minutes=45)).timestamp()
    before = make_windows(tracks, EE, max_gap_s=150, t_min=0, t_max=boundary)
    after = make_windows(tracks, EE, max_gap_s=150, t_min=boundary, t_max=1e12)
    hist = HIST_STEPS * STEP_S
    fut = max(HORIZONS_MIN) * 60
    assert before and after
    assert all(w.t0 + fut <= boundary for w in before)
    assert all(w.t0 - hist >= boundary for w in after)


def test_split_ranges_ordered_and_disjoint() -> None:
    names = ["fit", "val", "test", "test_night"]
    for a, b in zip(names, names[1:], strict=False):
        assert SPLITS[a][1] <= SPLITS[b][0]
    # the test block is the demo window, later than all demo training data
    assert SPLITS["test"][0] == datetime(2026, 6, 18, 17, tzinfo=UTC).timestamp()
