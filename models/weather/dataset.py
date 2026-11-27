"""Build the weather-model dataset from the IEM METAR archive.

Grid: one issue time every 30 min (:00 and :30 UTC) per station. Routine METARs come at
about :50-:56 (KBOW every 20 min), so a 30-min grid sees the latest report at ages from a
few minutes to about an hour, like the live 5-min cycle does, while keeping the set small
(~300k issue times x 4 leads). Hourly would always see the same age; 5-min would mostly
repeat rows.

Leads are a feature (`lead_h` in {0, 1, 2, 3}) of one pooled model, not 4 models: the
leads share almost all structure, and one artifact is simpler to ship and test.

Split by time (never random), by *target* time so no label crosses a boundary:
  train  2024-11-01 .. 2026-03-31
  val    2026-04-01 .. 2026-05-31  (early stopping + reporting only)
  test   2026-06-01 .. 2026-10-31  (storm season; never used for any choice)
"""

from __future__ import annotations

import csv
import hashlib
import json
import pickle
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from models.common.metar import MetarParseError, parse_metar
from models.weather.labels import label_at
from skycheck.ml.weather_features import (
    FEATURE_SET_VERSION,
    StationSeries,
    WxObs,
    build_features,
    feature_names,
    group_by_station,
    obs_from_metar,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CSV = REPO_ROOT / "data" / "raw" / "iem" / "asos_metar_20241101_20261101.csv"
CACHE_DIR = REPO_ROOT / "data" / "cache" / "weather"
GCS_RAW = "gs://skycheck-i4-4311-skycheck/raw/iem/asos_metar_20241101_20261101.csv"

LEADS_H: tuple[int, ...] = (0, 1, 2, 3)
GRID = timedelta(minutes=30)
SPLITS: dict[str, tuple[datetime, datetime]] = {  # [start, end) on target time
    "train": (datetime(2024, 11, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)),
    "val": (datetime(2026, 4, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)),
    "test": (datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)),
}
WARMUP = timedelta(hours=6)  # first issue time: data start + LOOKBACK


@dataclass
class History:
    series: dict[str, StationSeries]
    coords: dict[str, tuple[float, float]]
    stations: list[str]
    sha256: str
    n_rows: int
    parse_errors: int
    first: datetime
    last: datetime


@dataclass
class Dataset:
    split: str
    X: np.ndarray
    y: np.ndarray  # below limits (0/1)
    y_ts: np.ndarray
    y_vis: np.ndarray
    y_ceil: np.ndarray
    lead_h: np.ndarray
    station: np.ndarray  # str
    issue_time: np.ndarray  # epoch s
    persistence: np.ndarray  # 1 if below (or unknown) at t
    persistence_unknown: np.ndarray  # state at t unknown -> counted as positive
    excluded_unknown_label: dict[int, int] = field(default_factory=dict)


def resolve_csv(path: str | None) -> Path:
    """Local path, or a gs:// URI downloaded once into data/cache/."""
    if path is None:
        return DEFAULT_CSV
    if path.startswith("gs://"):
        from google.cloud import storage  # type: ignore[attr-defined]

        bucket, _, blob = path[5:].partition("/")
        dest = CACHE_DIR / "raw" / Path(blob).name
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            storage.Client().bucket(bucket).blob(blob).download_to_filename(str(dest))
        return dest
    return Path(path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_history(path: Path) -> History:
    obs: list[WxObs] = []
    coords: dict[str, tuple[float, float]] = {}
    errors = 0
    n = 0
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            n += 1
            icao = "K" + row["station"]
            ref = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            coords.setdefault(icao, (float(row["lat"]), float(row["lon"])))
            try:
                m = parse_metar(row["metar"], ref_time=ref)
                o = obs_from_metar(m, station=icao)
            except (MetarParseError, ValueError):
                errors += 1
                continue
            # The archive's `valid` is authoritative for the time (IEM resolves the month).
            obs.append(_with_time(o, ref))
    series = group_by_station(obs)
    times = [o.observed_at for o in obs]
    return History(
        series=series,
        coords=coords,
        stations=sorted(series),
        sha256=sha256_file(path),
        n_rows=n,
        parse_errors=errors,
        first=min(times),
        last=max(times),
    )


def _with_time(o: WxObs, t: datetime) -> WxObs:
    from dataclasses import replace

    return replace(o, observed_at=t)


def _grid(start: datetime, end: datetime) -> list[datetime]:
    out = []
    t = start
    while t < end:
        out.append(t)
        t += GRID
    return out


def build(hist: History, split: str) -> Dataset:
    lo, hi = SPLITS[split]
    data_start = hist.first.replace(minute=0, second=0, microsecond=0) + WARMUP
    start = max(lo, data_start)
    names = feature_names(hist.stations)
    rows: list[list[float]] = []
    ys: list[tuple[int, int, int, int]] = []
    meta: list[tuple[float, str, float, int, int]] = []
    excluded: Counter[int] = Counter()
    for t in _grid(start, hi):
        cache: dict[str, dict[str, float]] = {}
        for st in hist.stations:
            s = hist.series[st]
            now = label_at(s, t)
            for lead in LEADS_H:
                target = t + timedelta(hours=lead)
                if not (lo <= target < hi):
                    continue
                lab = label_at(s, target)
                if lab is None:
                    excluded[lead] += 1
                    continue
                rows.append(
                    build_features(
                        hist.series,
                        st,
                        t,
                        lead,
                        stations=hist.stations,
                        coords=hist.coords,
                        own_cache=cache,
                    )
                )
                ys.append((int(lab.below), int(lab.ts), int(lab.vis), int(lab.ceiling)))
                pers_unknown = now is None
                pers = 1 if pers_unknown or (now is not None and now.below) else 0
                meta.append((t.timestamp(), st, float(lead), pers, int(pers_unknown)))
    X = np.asarray(rows, dtype=np.float32).reshape(-1, len(names))
    Y = np.asarray(ys, dtype=np.int8).reshape(-1, 4)
    return Dataset(
        split=split,
        X=X,
        y=Y[:, 0],
        y_ts=Y[:, 1],
        y_vis=Y[:, 2],
        y_ceil=Y[:, 3],
        lead_h=np.asarray([m[2] for m in meta], dtype=np.float32),
        station=np.asarray([m[1] for m in meta]),
        issue_time=np.asarray([m[0] for m in meta], dtype=np.float64),
        persistence=np.asarray([m[3] for m in meta], dtype=np.int8),
        persistence_unknown=np.asarray([m[4] for m in meta], dtype=np.int8),
        excluded_unknown_label=dict(sorted(excluded.items())),
    )


def load_all(
    csv_path: str | None = None, *, use_cache: bool = True
) -> tuple[History, dict[str, Dataset]]:
    """History + train/val/test datasets, cached on disk by data hash + feature version."""
    path = resolve_csv(csv_path)
    hist = load_history(path)
    key = f"{hist.sha256[:16]}-f{FEATURE_SET_VERSION}"
    cache = CACHE_DIR / f"datasets-{key}.pkl"
    if use_cache and cache.exists():
        with cache.open("rb") as f:
            sets: dict[str, Dataset] = pickle.load(f)  # noqa: S301 - our own local cache
        return hist, sets
    sets = {name: build(hist, name) for name in SPLITS}
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with cache.open("wb") as f:
        pickle.dump(sets, f)
    return hist, sets


def manifest_sha256() -> str | None:
    """SHA-256 recorded by scripts/fetch_history.py, to cross-check the file we read."""
    mpath = DEFAULT_CSV.parent / "manifest.json"
    if not mpath.exists():
        return None
    data = json.loads(mpath.read_text())
    for pull in data.get("pulls", []):
        if pull.get("file") == DEFAULT_CSV.name:
            return str(pull.get("sha256"))
    return None
