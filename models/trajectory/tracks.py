"""Per-aircraft tracks from recorded traffic snapshots, and history/future windows.

Input: the recorder layout `<root>/<YYYY-MM-DD>/traffic/<HHMMSS>Z.json.gz` (RawFetch JSON whose
payload is OpenSky `states/all`). Read with the ingest layer's own storage + parser
(`open_storage`, `decode`, `parse_raw`), read-only, so the model sees exactly what replay sees.

Stitching: one track per icao24, fixes keyed by the state's `time_position` (falls back to
`last_contact`, then the snapshot time); the same fix repeated in consecutive snapshots is
kept once. Dropped: `on_ground`, no position, physically impossible jumps (> MAX_JUMP_MPH from
the previous kept fix). Altitude: barometric (index 7), else geometric (13), metres -> ft.
A track is cut wherever on_ground appears, so a landing and the next take-off never stitch.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from skycheck.ingest.parse import parse_raw
from skycheck.ingest.storage import decode, open_storage, parse_key
from skycheck.ml.trajectory_features import (
    HIST_STEPS,
    HORIZONS_MIN,
    STEP_S,
    Fix,
    descriptor,
    future_norm,
    history_grid,
    interp,
    make_frame,
    nearest_entry_exit_mi,
    to_local,
)

M_TO_FT = 3.280839895
MAX_JUMP_MPH = 700.0
MAX_ALT_FT = 10_000.0  # windows above this are not air-taxi relevant traffic
REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRY_EXIT_GEOJSON = REPO_ROOT / "data" / "corridor" / "entry_exit.geojson"


@dataclass
class Track:
    icao24: str
    source: str  # recordings root label
    fixes: list[Fix] = field(default_factory=list)


@dataclass(frozen=True)
class Window:
    icao24: str
    source: str
    t0: float
    desc: np.ndarray  # raw descriptor
    fut_xy: np.ndarray  # normalised offsets, len 2H
    fut_dalt: np.ndarray  # ft, len H
    norm_mi_per_min: float
    lat0: float
    lon0: float
    heading_deg: float
    alt0_ft: float | None
    ee_dist_mi: float
    # absolute truth + the dead-reckoning inputs, for evaluation
    truth_latlon: tuple[tuple[float, float], ...]
    dr_vel_en_mi_per_min: tuple[float, float]


def load_entry_exit(path: Path = ENTRY_EXIT_GEOJSON) -> list[tuple[str, float, float]]:
    """(ident, lat, lon) of every corridor entry/exit point."""
    gj = json.loads(path.read_text())
    out = []
    for f in gj["features"]:
        lon, lat = f["geometry"]["coordinates"][:2]
        out.append((str(f["properties"].get("ident", "")), float(lat), float(lon)))
    return out


def _alt_ft(s: list[object]) -> float | None:
    for idx in (7, 13):
        v = s[idx]
        if isinstance(v, int | float) and math.isfinite(float(v)):
            return float(v) * M_TO_FT
    return None


def snapshot_keys(
    root: str | Path, dates: Iterable[str] | None = None, until: datetime | None = None
) -> list[tuple[datetime, str]]:
    storage = open_storage(root)
    keys: list[tuple[datetime, str]] = []
    wanted = set(dates) if dates is not None else None
    for key in storage.list(""):
        parsed = parse_key(key)
        if parsed is None or parsed[1] != "traffic":
            continue
        if until is not None and parsed[2] > until:
            continue
        if wanted is not None and parsed[0] not in wanted:
            continue
        keys.append((parsed[2], key))
    return sorted(keys)


def iter_states(
    root: str | Path, dates: Iterable[str] | None = None, until: datetime | None = None
) -> Iterator[tuple[datetime, list[object]]]:
    """(snapshot time, state vector) for every parseable state in every ok snapshot."""
    storage = open_storage(root)
    for when, key in snapshot_keys(root, dates, until):
        result = parse_raw(decode(storage.read(key)))
        if not result.ok:
            continue
        for rec in result.records:
            yield when, json.loads(rec.payload)


def build_tracks(
    root: str | Path,
    label: str,
    dates: Iterable[str] | None = None,
    until: datetime | None = None,
) -> list[Track]:
    raw: dict[str, dict[float, tuple[float, float, float | None, bool]]] = defaultdict(dict)
    for when, s in iter_states(root, dates, until):
        icao = str(s[0]).lower()
        lon, lat = s[5], s[6]
        on_ground = bool(s[8])
        t = s[3] if isinstance(s[3], int | float) else s[4]
        if not isinstance(t, int | float):
            t = when.timestamp()
        if not isinstance(lat, int | float) or not isinstance(lon, int | float):
            if not on_ground:
                continue
            lat = lon = math.nan
        raw[icao].setdefault(float(t), (float(lat), float(lon), _alt_ft(s), on_ground))
    tracks: list[Track] = []
    for icao in sorted(raw):
        cur = Track(icao, label)
        for t in sorted(raw[icao]):
            lat, lon, alt, on_ground = raw[icao][t]
            if on_ground:
                if cur.fixes:
                    tracks.append(cur)
                cur = Track(icao, label)
                continue
            if cur.fixes:
                p = cur.fixes[-1]
                dist = math.hypot(
                    (lon - p.lon) * 69.17 * math.cos(math.radians(lat)),
                    (lat - p.lat) * 69.17,
                )
                if dist / max((t - p.t) / 3600.0, 1e-9) > MAX_JUMP_MPH:
                    continue
            cur.fixes.append(Fix(t, lat, lon, alt))
        if cur.fixes:
            tracks.append(cur)
    return [tr for tr in tracks if len(tr.fixes) >= 3]


def make_windows(
    tracks: Sequence[Track],
    entry_exit: Sequence[tuple[float, float]],
    *,
    max_gap_s: float,
    t_min: float,
    t_max: float,
    stride_s: float = STEP_S,
    horizons_min: Sequence[int] = HORIZONS_MIN,
) -> list[Window]:
    """Windows whose WHOLE span (history start .. last horizon) lies in [t_min, t_max].

    That is the no-leakage rule for a time split: a window never straddles a boundary.
    Grid times t0 are aligned to multiples of `stride_s` (deterministic).
    """
    hist_s = HIST_STEPS * STEP_S
    fut_s = max(horizons_min) * 60.0
    out: list[Window] = []
    for tr in tracks:
        fx = tr.fixes
        first = max(fx[0].t + hist_s, t_min + hist_s)
        last = min(fx[-1].t - fut_s, t_max - fut_s)
        t0 = math.ceil(first / stride_s) * stride_s
        while t0 <= last:
            grid = history_grid(fx, t0, max_gap_s)
            if grid is not None and grid[-1].alt_ft is not None and grid[-1].alt_ft <= MAX_ALT_FT:
                frame = make_frame(grid)
                fut = future_norm(fx, frame, horizons_min, max_gap_s)
                if fut is not None:
                    truth = []
                    for h in horizons_min:
                        f = interp(fx, t0 + h * 60.0, max_gap_s)
                        assert f is not None
                        truth.append((f.lat, f.lon))
                    prev = grid[-2]
                    e, n = to_local(grid[-1].lat, grid[-1].lon, prev.lat, prev.lon)
                    dtm = (grid[-1].t - prev.t) / 60.0
                    out.append(
                        Window(
                            icao24=tr.icao24,
                            source=tr.source,
                            t0=t0,
                            desc=descriptor(grid, frame, entry_exit),
                            fut_xy=fut[0],
                            fut_dalt=fut[1],
                            norm_mi_per_min=frame.norm_mi_per_min,
                            lat0=frame.lat0,
                            lon0=frame.lon0,
                            heading_deg=frame.heading_deg,
                            alt0_ft=frame.alt0_ft,
                            ee_dist_mi=nearest_entry_exit_mi(frame.lat0, frame.lon0, entry_exit),
                            truth_latlon=tuple(truth),
                            dr_vel_en_mi_per_min=(e / dtm, n / dtm),
                        )
                    )
            t0 += stride_s
    return out


def files_sha256(
    root: str | Path, dates: Iterable[str] | None = None, until: datetime | None = None
) -> str:
    """Hash of (key, bytes) of every traffic snapshot used: identifies the training data."""
    storage = open_storage(root)
    h = hashlib.sha256()
    for _, key in snapshot_keys(root, dates, until):
        h.update(key.encode())
        h.update(hashlib.sha256(storage.read(key)).digest())
    return h.hexdigest()


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()
