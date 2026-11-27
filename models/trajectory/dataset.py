"""Time-split windows for the trajectory model.

Sources
  demo   data/fixtures/demo-day/recordings (2026-06-18 12Z .. 2026-06-19 04Z, adsb.lol
         reconstruction, 60 s snapshots; ADR 0003)
  local  the local recorder's OpenSky captures (data/recordings, git-ignored; anonymous
         OpenSky, ~3.6 min between snapshots, so continuations are interpolated over gaps of up
         to LOCAL_MAX_GAP_S). Optional: training runs without it.

Split by time, never random. A window belongs to a split only if its WHOLE span (5 min history
+ 10 min continuation) lies inside the split's range, so nothing crosses a boundary:
  fit    demo 12:00Z-15:30Z + all local days     (library for model selection)
  val    demo 15:30Z-17:00Z                      (choose K / clusters, calibrate radii)
  train  fit + val                               (the shipped library)
  test   demo 17:00Z-24:00Z (the demo window)    (never used for any choice)
  test_night demo 2026-06-19 00:00Z-04:00Z       (second, later test block; reported apart)
The local days are November 2026, i.e. after the test block in calendar time. They are other
aircraft on other days (no shared flight can leak), and they are not used for any choice.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from models.trajectory.tracks import (
    REPO_ROOT,
    Track,
    Window,
    build_tracks,
    make_windows,
)

DEMO_ROOT = REPO_ROOT / "data" / "fixtures" / "demo-day" / "recordings"
DEMO_DATES = ("2026-06-18", "2026-06-19")
LOCAL_ROOT_DEFAULT = REPO_ROOT / "data" / "recordings"
DEMO_MAX_GAP_S = 150.0  # 60 s snapshots: allow one missed snapshot
# The recorder keeps writing; training reads only snapshots up to this time so it reproduces.
LOCAL_UNTIL = datetime(2026, 11, 27, 6, 0, tzinfo=UTC)
LOCAL_MAX_GAP_S = 240.0  # ~217 s median spacing in the anonymous OpenSky captures


def _ts(y: int, mo: int, d: int, h: int, mi: int = 0) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp()


SPLITS: dict[str, tuple[float, float]] = {
    "fit": (_ts(2026, 6, 18, 12), _ts(2026, 6, 18, 15, 30)),
    "val": (_ts(2026, 6, 18, 15, 30), _ts(2026, 6, 18, 17)),
    "test": (_ts(2026, 6, 18, 17), _ts(2026, 6, 19, 0)),
    "test_night": (_ts(2026, 6, 19, 0), _ts(2026, 6, 19, 4)),
}


def demo_tracks(root: Path = DEMO_ROOT) -> list[Track]:
    return build_tracks(root, "demo", DEMO_DATES)


def local_tracks(root: Path | None) -> list[Track]:
    if root is None or not Path(root).exists():
        return []
    return build_tracks(root, "local", until=LOCAL_UNTIL)


def split_windows(
    demo: list[Track],
    local: list[Track],
    entry_exit: list[tuple[float, float]],
    names: tuple[str, ...],
) -> dict[str, list[Window]]:
    out: dict[str, list[Window]] = {}
    for name in names:
        lo, hi = SPLITS[name]
        w = make_windows(demo, entry_exit, max_gap_s=DEMO_MAX_GAP_S, t_min=lo, t_max=hi)
        if name == "fit":
            w += make_windows(local, entry_exit, max_gap_s=LOCAL_MAX_GAP_S, t_min=0.0, t_max=1e12)
        out[name] = w
    return out
